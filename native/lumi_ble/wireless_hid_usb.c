/*
 * User-space 2.4G & USB Wireless Peripheral Battery Collector for Lumi
 * Copyright (c) 2026 Lumi Contributors (GPL-3.0-or-later)
 *
 * Clean-room protocol implementations referenced from GPL-compatible specifications:
 * - Logitech HID++ 2.0 (0x046D, Vendor UsagePage 0xFF00):
 *   Referenced from Solaar (GPL-2.0-or-later) & libratbag (MIT).
 * - Razer 90-byte USB Control Transfers (0x1532, Class 0x07 IDs 0x80/0x84):
 *   Referenced from OpenRazer (GPL-2.0-or-later).
 *
 * macOS TCC Safety Guarantee:
 * - NEVER opens IOHIDManager / IOHIDDevice on UsagePage 0x01 (Generic Desktop Keyboard/Mouse),
 *   so macOS NEVER prompts for "Input Monitoring" permission.
 * - NEVER sends write reports to unknown proprietary 2.4G receivers (e.g., AULA-FIRE-75).
 */

#include "lowlevel.h"

#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/IOCFPlugIn.h>
#include <IOKit/hid/IOHIDLib.h>
#include <IOKit/hid/IOHIDKeys.h>
#include <IOKit/usb/IOUSBLib.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

#define LOGITECH_VID 0x046D
#define RAZER_VID    0x1532
#define APPLE_VID    0x05AC

#define HIDPP_SW_ID  0x0A
#define HIDPP_SHORT_LEN 7
#define HIDPP_LONG_LEN  20

/* ==========================================================================
 * Dynamic JSON String Builder (safe escaping, zero raw MAC/serial output)
 * ========================================================================== */

typedef struct {
    char *buf;
    size_t len;
    size_t cap;
} json_buf_t;

static void jb_init(json_buf_t *jb) {
    jb->cap = 2048;
    jb->len = 0;
    jb->buf = (char *)malloc(jb->cap);
    if (jb->buf) jb->buf[0] = '\0';
}

static void jb_ensure(json_buf_t *jb, size_t extra) {
    if (!jb->buf) return;
    if (jb->len + extra + 1 <= jb->cap) return;
    size_t next = jb->cap * 2;
    while (next < jb->len + extra + 1) next *= 2;
    char *nb = (char *)realloc(jb->buf, next);
    if (!nb) return;
    jb->buf = nb;
    jb->cap = next;
}

static void jb_append(json_buf_t *jb, const char *s) {
    if (!jb->buf || !s) return;
    size_t n = strlen(s);
    jb_ensure(jb, n);
    memcpy(jb->buf + jb->len, s, n);
    jb->len += n;
    jb->buf[jb->len] = '\0';
}

static void jb_append_escaped(json_buf_t *jb, const char *s) {
    jb_append(jb, "\"");
    if (s) {
        for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
            unsigned char c = *p;
            if (c == '"') jb_append(jb, "\\\"");
            else if (c == '\\') jb_append(jb, "\\\\");
            else if (c == '\n') jb_append(jb, " ");
            else if (c == '\r' || c == '\t') jb_append(jb, " ");
            else if (c >= 0x20) {
                jb_ensure(jb, 1);
                if (jb->buf) {
                    jb->buf[jb->len++] = (char)c;
                    jb->buf[jb->len] = '\0';
                }
            }
        }
    }
    jb_append(jb, "\"");
}

static void jb_append_entry(
    json_buf_t *jb,
    int *first,
    const char *raw_key,
    const char *name,
    const char *category,
    const char *transport,
    const char *state,
    const char *protocol,
    int vendor_id,
    int product_id,
    int battery,
    int charging,
    int voltage_mv
) {
    if (!*first) jb_append(jb, ",");
    *first = 0;
    char num_part[256];
    jb_append(jb, "{\"raw_key\":");
    jb_append_escaped(jb, raw_key ? raw_key : "");
    jb_append(jb, ",\"name\":");
    jb_append_escaped(jb, name ? name : "Wireless Device");
    jb_append(jb, ",\"category\":");
    jb_append_escaped(jb, category ? category : "accessory");
    jb_append(jb, ",\"transport\":");
    jb_append_escaped(jb, transport ? transport : "2.4g");
    jb_append(jb, ",\"state\":");
    jb_append_escaped(jb, state ? state : "connected");
    jb_append(jb, ",\"protocol\":");
    jb_append_escaped(jb, protocol ? protocol : "unknown");
    snprintf(
        num_part,
        sizeof(num_part),
        ",\"vendor_id\":%d,\"product_id\":%d,\"battery\":%d,\"charging\":%s,\"voltage_mv\":%d}",
        vendor_id,
        product_id,
        battery,
        charging ? "true" : "false",
        voltage_mv
    );
    jb_append(jb, num_part);
}

/* ==========================================================================
 * Pure Protocol Helpers: Logitech HID++ 2.0 & Li-Po Discharge Curve
 * ========================================================================== */

typedef struct {
    int mv;
    int pct;
} lipo_point_t;

/* Standard 3.7V/4.2V single-cell Li-Po discharge curve (Logitech GPW / G703 / G903) */
static const lipo_point_t kLipoCurve[] = {
    { 4180, 100 },
    { 4110,  95 },
    { 4060,  90 },
    { 3990,  80 },
    { 3930,  70 },
    { 3870,  60 },
    { 3820,  50 },
    { 3790,  40 },
    { 3770,  30 },
    { 3740,  20 },
    { 3680,  10 },
    { 3580,   5 },
    { 3500,   0 },
};

int lumi_hidpp_voltage_to_percent(int millivolts, int is_charging) {
    if (millivolts <= 0) return -1;
    int adj_mv = is_charging ? (millivolts - 65) : millivolts;
    int n = (int)(sizeof(kLipoCurve) / sizeof(kLipoCurve[0]));
    if (adj_mv >= kLipoCurve[0].mv) return 100;
    if (adj_mv <= kLipoCurve[n - 1].mv) return 0;
    for (int i = 0; i < n - 1; i++) {
        int hi_mv = kLipoCurve[i].mv;
        int lo_mv = kLipoCurve[i + 1].mv;
        if (adj_mv <= hi_mv && adj_mv >= lo_mv) {
            int hi_pct = kLipoCurve[i].pct;
            int lo_pct = kLipoCurve[i + 1].pct;
            double ratio = (double)(adj_mv - lo_mv) / (double)(hi_mv - lo_mv);
            int pct = (int)(lo_pct + ratio * (hi_pct - lo_pct) + 0.5);
            if (pct < 0) pct = 0;
            if (pct > 100) pct = 100;
            return pct;
        }
    }
    return 0;
}

int lumi_hidpp_parse_battery(
    uint16_t feature_id,
    const uint8_t *payload,
    int payload_len,
    int *out_percent,
    int *out_charging,
    int *out_voltage_mv
) {
    if (!payload || payload_len < 3 || !out_percent || !out_charging || !out_voltage_mv) {
        return 0;
    }
    *out_percent = -1;
    *out_charging = 0;
    *out_voltage_mv = 0;

    if (feature_id == 0x1004) {
        /* Unified Battery (func 1 get_status):
         * payload[0] = state_of_charge (0..100)
         * payload[1] = battery_level flags (8=full, 4=good, 2=low, 1=critical)
         * payload[2] = charging_status (0=discharging, 1=charging, 2=slow, 3=complete, 4=error)
         */
        uint8_t soc = payload[0];
        uint8_t lvl = payload[1];
        uint8_t status = payload[2];
        *out_charging = (status >= 1 && status <= 3) ? 1 : 0;
        if (soc >= 1 && soc <= 100) {
            *out_percent = (int)soc;
            return 1;
        }
        if (status == 3) {
            *out_percent = 100;
            return 1;
        }
        if (lvl & 0x08) { *out_percent = 95; return 1; }
        if (lvl & 0x04) { *out_percent = 65; return 1; }
        if (lvl & 0x02) { *out_percent = 20; return 1; }
        if (lvl & 0x01) { *out_percent = 5;  return 1; }
        return 0;
    }

    if (feature_id == 0x1000) {
        /* Battery Status (func 0 get_battery_level_status):
         * payload[0] = discharge_level (0..100)
         * payload[1] = discharge_next_level
         * payload[2] = status (0=discharging, 1=recharging, 2=final_stage, 3=complete, 4=slow)
         */
        uint8_t soc = payload[0];
        uint8_t status = payload[2];
        if (status >= 5) return 0; /* 5=invalid_battery, 6=thermal_error */
        *out_charging = (status >= 1 && status <= 4) ? 1 : 0;
        if (soc >= 1 && soc <= 100) {
            *out_percent = (int)soc;
            return 1;
        }
        if (status == 3) {
            *out_percent = 100;
            return 1;
        }
        return 0;
    }

    if (feature_id == 0x1001) {
        /* Battery Voltage (func 0 get_battery_voltage):
         * payload[0..1] = big-endian voltage in mV
         * payload[2] = flags (bit 0x80 = external power, bits 0..2: 0=charging, 1=complete, 2=fast, 7=error)
         */
        int mv = ((int)payload[0] << 8) | (int)payload[1];
        if (mv < 2500 || mv > 5000) return 0;
        uint8_t flags = payload[2];
        int ext_pwr = (flags & 0x80) != 0;
        int chg_code = (flags & 0x07);
        int charging = (ext_pwr && chg_code != 0x07) ? 1 : 0;
        *out_charging = charging;
        *out_voltage_mv = mv;
        if (ext_pwr && chg_code == 0x01) {
            *out_percent = 100;
            return 1;
        }
        int pct = lumi_hidpp_voltage_to_percent(mv, charging);
        if (pct < 0) return 0;
        *out_percent = pct;
        return 1;
    }

    return 0;
}

/* ==========================================================================
 * Pure Protocol Helpers: Razer 90-byte USB Report & XOR CRC
 * ========================================================================== */

uint8_t lumi_razer_compute_crc(const uint8_t *report90) {
    if (!report90) return 0;
    uint8_t crc = 0;
    for (int i = 2; i < 88; i++) {
        crc ^= report90[i];
    }
    return crc;
}

void lumi_razer_build_report(
    uint8_t *out_report90,
    uint8_t transaction_id,
    uint8_t cmd_class,
    uint8_t cmd_id,
    uint8_t data_size
) {
    if (!out_report90) return;
    memset(out_report90, 0, 90);
    out_report90[0] = 0x00; /* New Command */
    out_report90[1] = transaction_id;
    out_report90[5] = data_size;
    out_report90[6] = cmd_class;
    out_report90[7] = cmd_id;
    out_report90[88] = lumi_razer_compute_crc(out_report90);
}

int lumi_razer_parse_battery_report(
    const uint8_t *resp90,
    uint8_t expected_cmd_id,
    int is_wireless_dongle,
    int *out_value
) {
    if (!resp90 || !out_value) return -2;
    if (resp90[6] != 0x07) return -2;
    if ((resp90[7] & 0x7F) != (expected_cmd_id & 0x7F)) return -2;
    if (lumi_razer_compute_crc(resp90) != resp90[88]) return -2;
    if (resp90[0] != 0x02) return -1; /* Not successful (busy/timeout/unsupported) */

    if (expected_cmd_id == 0x80) {
        uint8_t raw = resp90[9];
        if (raw == 0 && is_wireless_dongle) {
            *out_value = -1;
            return 0; /* Wireless peripheral is asleep or powered off */
        }
        int pct = (int)((raw * 100 + 127) / 255);
        if (pct < 0) pct = 0;
        if (pct > 100) pct = 100;
        *out_value = pct;
        return 1;
    }
    if (expected_cmd_id == 0x84) {
        *out_value = (resp90[9] != 0) ? 1 : 0;
        return 1;
    }
    return -2;
}

/* ==========================================================================
 * CF / IOKit Property Helpers
 * ========================================================================== */

static int cf_dict_set_int(CFMutableDictionaryRef dict, CFStringRef key, int val) {
    CFNumberRef num = CFNumberCreate(kCFAllocatorDefault, kCFNumberIntType, &val);
    if (!num) return 0;
    CFDictionarySetValue(dict, key, num);
    CFRelease(num);
    return 1;
}

static int hid_get_int_prop(IOHIDDeviceRef dev, CFStringRef key, int fallback) {
    CFTypeRef ref = IOHIDDeviceGetProperty(dev, key);
    if (ref && CFGetTypeID(ref) == CFNumberGetTypeID()) {
        int val = fallback;
        if (CFNumberGetValue((CFNumberRef)ref, kCFNumberIntType, &val)) {
            return val;
        }
    }
    return fallback;
}

static void hid_get_str_prop(IOHIDDeviceRef dev, CFStringRef key, char *out, size_t out_sz) {
    if (!out || out_sz == 0) return;
    out[0] = '\0';
    CFTypeRef ref = IOHIDDeviceGetProperty(dev, key);
    if (ref && CFGetTypeID(ref) == CFStringGetTypeID()) {
        CFStringGetCString((CFStringRef)ref, out, (CFIndex)out_sz, kCFStringEncodingUTF8);
    }
}

static int ioreg_get_int(io_registry_entry_t entry, CFStringRef key, int fallback) {
    CFTypeRef ref = IORegistryEntryCreateCFProperty(entry, key, kCFAllocatorDefault, 0);
    if (!ref) return fallback;
    int val = fallback;
    if (CFGetTypeID(ref) == CFNumberGetTypeID()) {
        CFNumberGetValue((CFNumberRef)ref, kCFNumberIntType, &val);
    }
    CFRelease(ref);
    return val;
}

static void ioreg_get_str(io_registry_entry_t entry, CFStringRef key, char *out, size_t out_sz) {
    if (!out || out_sz == 0) return;
    out[0] = '\0';
    CFTypeRef ref = IORegistryEntryCreateCFProperty(entry, key, kCFAllocatorDefault, 0);
    if (!ref) return;
    if (CFGetTypeID(ref) == CFStringGetTypeID()) {
        CFStringGetCString((CFStringRef)ref, out, (CFIndex)out_sz, kCFStringEncodingUTF8);
    }
    CFRelease(ref);
}

static void trim_whitespace(char *s) {
    if (!s) return;
    size_t len = strlen(s);
    while (len > 0 && (s[len - 1] == ' ' || s[len - 1] == '\t' || s[len - 1] == '\r' || s[len - 1] == '\n')) {
        s[--len] = '\0';
    }
}

/* ==========================================================================
 * Channel A: Logitech HID++ 2.0 / 1.0 Receiver & Wired Collector (0x046D)
 * ========================================================================== */

#define MAX_HIDPP_GROUPS 12
#define MAX_GROUP_HANDLES 4

typedef struct {
    int location_id;
    int product_id;
    char product_name[128];
    IOHIDDeviceRef handles[MAX_GROUP_HANDLES];
    uint8_t report_bufs[MAX_GROUP_HANDLES][64];
    int max_out_len[MAX_GROUP_HANDLES];
    int handle_count;
} hidpp_group_t;

typedef struct {
    uint8_t expected_dev;
    uint8_t expected_sub;
    uint8_t expected_sw;
    int got_reply;
    int is_error;
    uint8_t error_code;
    uint8_t reply[64];
    CFIndex reply_len;
} hidpp_wait_ctx_t;

static hidpp_wait_ctx_t *g_active_hidpp_wait = NULL;
static CFStringRef kLumiHidppRunLoopMode = CFSTR("io.github.lumi.hidpp.poll");

static void hidpp_input_callback(
    void *context,
    IOReturn result,
    void *sender,
    IOHIDReportType type,
    uint32_t reportID,
    uint8_t *report,
    CFIndex reportLength
) {
    (void)context;
    (void)result;
    (void)sender;
    (void)type;
    (void)reportID;
    hidpp_wait_ctx_t *wait_ctx = g_active_hidpp_wait;
    if (!wait_ctx || wait_ctx->got_reply || !report || reportLength < 7) return;

    uint8_t rpt_id = report[0];
    if (rpt_id != 0x10 && rpt_id != 0x11 && rpt_id != 0x12) return;
    uint8_t dev_idx = report[1];
    if (dev_idx != wait_ctx->expected_dev && !(wait_ctx->expected_dev == 0xFF && dev_idx == 0x00)) {
        return;
    }

    /* HID++ 1.0 error packet: [0x10, devIdx, 0x8F, subId, reg/func, errCode, 0x00] */
    if (report[2] == 0x8F && report[3] == wait_ctx->expected_sub) {
        wait_ctx->is_error = 1;
        wait_ctx->error_code = report[5];
        wait_ctx->got_reply = 1;
        CFRunLoopStop(CFRunLoopGetCurrent());
        return;
    }
    /* HID++ 2.0 error packet: [0x10/0x11, devIdx, 0xFF, featIdx, func_swId, errCode, ...] */
    if (report[2] == 0xFF && report[3] == wait_ctx->expected_sub) {
        wait_ctx->is_error = 1;
        wait_ctx->error_code = report[5];
        wait_ctx->got_reply = 1;
        CFRunLoopStop(CFRunLoopGetCurrent());
        return;
    }

    if (report[2] != wait_ctx->expected_sub) return;
    if (wait_ctx->expected_sw != 0 && (report[3] & 0x0F) != wait_ctx->expected_sw) return;

    CFIndex copy_n = reportLength < (CFIndex)sizeof(wait_ctx->reply) ? reportLength : (CFIndex)sizeof(wait_ctx->reply);
    memcpy(wait_ctx->reply, report, (size_t)copy_n);
    wait_ctx->reply_len = copy_n;
    wait_ctx->got_reply = 1;
    CFRunLoopStop(CFRunLoopGetCurrent());
}

static int hidpp_exchange(
    hidpp_group_t *grp,
    uint8_t dev_idx,
    uint8_t sub_or_feat,
    uint8_t func_or_reg,
    uint8_t sw_id,
    uint8_t p0,
    uint8_t p1,
    uint8_t p2,
    double timeout_sec,
    hidpp_wait_ctx_t *out_wait
) {
    memset(out_wait, 0, sizeof(*out_wait));
    out_wait->expected_dev = dev_idx;
    out_wait->expected_sub = sub_or_feat;
    out_wait->expected_sw = sw_id;

    /* Pick a long-report handle (20B) if available, else short-report handle (7B) */
    IOHIDDeviceRef send_handle = NULL;
    int use_long = 0;
    for (int i = 0; i < grp->handle_count; i++) {
        if (grp->max_out_len[i] >= HIDPP_LONG_LEN) {
            send_handle = grp->handles[i];
            use_long = 1;
            break;
        }
    }
    if (!send_handle && grp->handle_count > 0) {
        send_handle = grp->handles[0];
        use_long = 0;
    }
    if (!send_handle) return 0;

    uint8_t pkt[HIDPP_LONG_LEN];
    memset(pkt, 0, sizeof(pkt));
    pkt[0] = use_long ? 0x11 : 0x10;
    pkt[1] = dev_idx;
    pkt[2] = sub_or_feat;
    pkt[3] = sw_id ? (uint8_t)((func_or_reg << 4) | (sw_id & 0x0F)) : func_or_reg;
    pkt[4] = p0;
    pkt[5] = p1;
    pkt[6] = p2;
    CFIndex pkt_len = use_long ? HIDPP_LONG_LEN : HIDPP_SHORT_LEN;

    g_active_hidpp_wait = out_wait;
    IOReturn kr = IOHIDDeviceSetReport(send_handle, kIOHIDReportTypeOutput, pkt[0], pkt, pkt_len);
    if (kr != kIOReturnSuccess && use_long) {
        /* Fallback to 7-byte short report 0x10 */
        pkt[0] = 0x10;
        for (int i = 0; i < grp->handle_count; i++) {
            if (grp->max_out_len[i] >= HIDPP_SHORT_LEN) {
                kr = IOHIDDeviceSetReport(grp->handles[i], kIOHIDReportTypeOutput, 0x10, pkt, HIDPP_SHORT_LEN);
                if (kr == kIOReturnSuccess) break;
            }
        }
    }
    if (kr != kIOReturnSuccess) {
        g_active_hidpp_wait = NULL;
        return 0;
    }

    double deadline = CFAbsoluteTimeGetCurrent() + timeout_sec;
    while (!out_wait->got_reply) {
        double rem = deadline - CFAbsoluteTimeGetCurrent();
        if (rem <= 0.0) break;
        CFRunLoopRunInMode(kLumiHidppRunLoopMode, rem > 0.03 ? 0.03 : rem, true);
    }
    g_active_hidpp_wait = NULL;
    return out_wait->got_reply && !out_wait->is_error;
}

static int is_logitech_receiver(int pid, const char *prod_name, int *out_max_slots, int *out_is_bolt) {
    *out_is_bolt = (pid == 0xC548);
    if (pid == 0xC52B || pid == 0xC532 || pid == 0xC548) {
        *out_max_slots = 6; /* Unifying / Bolt */
        return 1;
    }
    if (
        pid == 0xC539 || pid == 0xC53A || pid == 0xC53D || pid == 0xC53F ||
        pid == 0xC541 || pid == 0xC545 || pid == 0xC547 || pid == 0xC54D ||
        pid == 0xC52F || pid == 0xC534 || pid == 0xC537
    ) {
        *out_max_slots = 2; /* Lightspeed gaming receiver (supports 1 or 2-in-1 pairing) */
        return 1;
    }
    if (prod_name && (strstr(prod_name, "Receiver") || strstr(prod_name, "RECEIVER"))) {
        *out_max_slots = 4;
        return 1;
    }
    *out_max_slots = 1;
    return 0;
}

static const char *logitech_friendly_name_for_pid(int pid, const char *fallback) {
    switch (pid) {
        case 0xC094: return "G PRO X SUPERLIGHT";
        case 0xC09B: return "G PRO X SUPERLIGHT 2";
        case 0xC088: return "G PRO Wireless";
        case 0xC343: return "G913 TKL";
        case 0xC33F: return "G915 / G913";
        case 0xC547: return "G PRO X SUPERLIGHT";
        case 0xC54D: return "G PRO X SUPERLIGHT 2";
        default: break;
    }
    if (fallback && fallback[0]) return fallback;
    return "Logitech Wireless";
}

static const char *guess_logitech_category(const char *name, int dev_kind_code) {
    /* HID++ device type: 1=keyboard, 2=mouse, 3=numpad, 4=presenter, 8=trackball, 9=touchpad */
    if (dev_kind_code == 1 || dev_kind_code == 3) return "keyboard";
    if (dev_kind_code == 2 || dev_kind_code == 8 || dev_kind_code == 9) return "mouse";
    if (name) {
        if (strstr(name, "G913") || strstr(name, "G915") || strstr(name, "Keyboard") || strstr(name, "MX Keys") || strstr(name, "TKL")) {
            return "keyboard";
        }
    }
    return "mouse";
}

static int hidpp_query_feature_index(hidpp_group_t *grp, uint8_t dev_idx, uint16_t feature_id, int *out_offline) {
    hidpp_wait_ctx_t w;
    int ok = hidpp_exchange(
        grp,
        dev_idx,
        0x00, /* Root 0x0000 */
        0x00, /* getFeature */
        HIDPP_SW_ID,
        (uint8_t)(feature_id >> 8),
        (uint8_t)(feature_id & 0xFF),
        0x00,
        0.13,
        &w
    );
    if (!ok) {
        if (!w.got_reply || (w.is_error && (w.error_code == 0x04 || w.error_code == 0x07 || w.error_code == 0x08))) {
            if (out_offline) *out_offline = 1;
        } else if (w.is_error && w.error_code == 0x09) {
            if (out_offline) *out_offline = -1; /* Empty receiver slot */
        }
        return 0;
    }
    return (int)w.reply[4];
}

static void hidpp_read_device_name_20(hidpp_group_t *grp, uint8_t dev_idx, uint8_t name_feat_idx, char *out_name, size_t out_sz, int *out_type) {
    if (!out_name || out_sz < 4) return;
    hidpp_wait_ctx_t w;
    if (!hidpp_exchange(grp, dev_idx, name_feat_idx, 0x00, HIDPP_SW_ID, 0, 0, 0, 0.10, &w)) {
        return;
    }
    int total_len = (int)w.reply[4];
    if (total_len <= 0) return;
    if (total_len >= (int)out_sz) total_len = (int)out_sz - 1;

    char tmp[128];
    memset(tmp, 0, sizeof(tmp));
    int pos = 0;
    while (pos < total_len && pos < (int)sizeof(tmp) - 1) {
        if (!hidpp_exchange(grp, dev_idx, name_feat_idx, 0x01, HIDPP_SW_ID, (uint8_t)pos, 0, 0, 0.10, &w)) {
            break;
        }
        int avail = (int)w.reply_len - 4;
        if (avail <= 0) break;
        for (int i = 0; i < avail && pos < total_len && pos < (int)sizeof(tmp) - 1; i++) {
            uint8_t ch = w.reply[4 + i];
            if (ch == 0) { pos = total_len; break; }
            tmp[pos++] = (char)ch;
        }
    }
    tmp[pos] = '\0';
    trim_whitespace(tmp);
    if (tmp[0]) {
        snprintf(out_name, out_sz, "%s", tmp);
    }
    if (out_type && hidpp_exchange(grp, dev_idx, name_feat_idx, 0x02, HIDPP_SW_ID, 0, 0, 0, 0.08, &w)) {
        /*HID++ 0x0005 getDeviceType: 0=keyboard, 3=mouse */
        int dt = (int)w.reply[4];
        if (dt == 0 || dt == 2) *out_type = 1;
        else if (dt == 3 || dt == 4 || dt == 5) *out_type = 2;
    }
}

static int hidpp_read_receiver_slot_info(
    hidpp_group_t *grp,
    int slot,
    int is_bolt,
    char *out_name,
    size_t out_sz,
    int *out_kind
) {
    /* Queries receiver flash register 0xB5 (devIndex 0xFF) — works even when mouse/keyboard is asleep! */
    hidpp_wait_ctx_t w;
    if (is_bolt) {
        if (hidpp_exchange(grp, 0xFF, 0x83, 0xB5, 0, (uint8_t)(0x60 + slot), 0x00, 0x00, 0.08, &w) && w.reply_len >= 8) {
            int nlen = (int)w.reply[6];
            int avail = (int)w.reply_len - 7;
            if (nlen > avail) nlen = avail;
            if (nlen > 0 && nlen < (int)out_sz) {
                memcpy(out_name, &w.reply[7], (size_t)nlen);
                out_name[nlen] = '\0';
                trim_whitespace(out_name);
                return 1;
            }
        }
        return 0;
    }

    /* Unifying / Lightspeed pairing info 0x20 + (slot - 1) */
    int has_paired = 0;
    if (hidpp_exchange(grp, 0xFF, 0x83, 0xB5, 0, (uint8_t)(0x20 + slot - 1), 0x00, 0x00, 0.08, &w) && w.reply_len >= 12) {
        int dev_type = (int)(w.reply[11] & 0x0F);
        if (dev_type != 0) {
            has_paired = 1;
            if (out_kind) *out_kind = dev_type;
        }
    }
    /* Unifying / Lightspeed paired device name 0x40 + (slot - 1) */
    if (hidpp_exchange(grp, 0xFF, 0x83, 0xB5, 0, (uint8_t)(0x40 + slot - 1), 0x00, 0x00, 0.08, &w) && w.reply_len >= 7) {
        int nlen = (int)w.reply[5];
        int avail = (int)w.reply_len - 6;
        if (nlen > avail) nlen = avail;
        if (nlen > 0 && nlen < (int)out_sz) {
            memcpy(out_name, &w.reply[6], (size_t)nlen);
            out_name[nlen] = '\0';
            trim_whitespace(out_name);
            has_paired = 1;
        }
    }
    return has_paired;
}

static void collect_logitech_hidpp(json_buf_t *jb, int *first_entry) {
    IOHIDManagerRef mgr = IOHIDManagerCreate(kCFAllocatorDefault, kIOHIDOptionsTypeNone);
    if (!mgr) return;

    CFMutableDictionaryRef match = CFDictionaryCreateMutable(
        kCFAllocatorDefault, 2, &kCFTypeDictionaryKeyCallBacks, &kCFTypeDictionaryValueCallBacks
    );
    if (!match) {
        CFRelease(mgr);
        return;
    }
    /* STRICT TCC REDLINE: Only match VendorID=0x046D AND PrimaryUsagePage=0xFF00 */
    cf_dict_set_int(match, CFSTR(kIOHIDVendorIDKey), LOGITECH_VID);
    cf_dict_set_int(match, CFSTR(kIOHIDPrimaryUsagePageKey), 0xFF00);
    IOHIDManagerSetDeviceMatching(mgr, match);
    CFRelease(match);

    CFSetRef dev_set = IOHIDManagerCopyDevices(mgr);
    if (!dev_set) {
        CFRelease(mgr);
        return;
    }

    CFIndex count = CFSetGetCount(dev_set);
    if (count <= 0) {
        CFRelease(dev_set);
        CFRelease(mgr);
        return;
    }

    const void **raw_devs = (const void **)calloc((size_t)count, sizeof(void *));
    if (!raw_devs) {
        CFRelease(dev_set);
        CFRelease(mgr);
        return;
    }
    CFSetGetValues(dev_set, raw_devs);

    hidpp_group_t groups[MAX_HIDPP_GROUPS];
    memset(groups, 0, sizeof(groups));
    int group_count = 0;

    for (CFIndex i = 0; i < count; i++) {
        IOHIDDeviceRef dev = (IOHIDDeviceRef)raw_devs[i];
        int vid = hid_get_int_prop(dev, CFSTR(kIOHIDVendorIDKey), 0);
        int up  = hid_get_int_prop(dev, CFSTR(kIOHIDPrimaryUsagePageKey), 0);
        /* Defense-in-depth TCC guard: NEVER touch UsagePage 0x01 */
        if (vid != LOGITECH_VID || up != 0xFF00) continue;

        int loc = hid_get_int_prop(dev, CFSTR(kIOHIDLocationIDKey), (int)i);
        int pid = hid_get_int_prop(dev, CFSTR(kIOHIDProductIDKey), 0);
        int max_out = hid_get_int_prop(dev, CFSTR(kIOHIDMaxOutputReportSizeKey), 20);

        int g_idx = -1;
        for (int g = 0; g < group_count; g++) {
            if (groups[g].location_id == loc && groups[g].product_id == pid) {
                g_idx = g;
                break;
            }
        }
        if (g_idx < 0 && group_count < MAX_HIDPP_GROUPS) {
            g_idx = group_count++;
            groups[g_idx].location_id = loc;
            groups[g_idx].product_id = pid;
            hid_get_str_prop(dev, CFSTR(kIOHIDProductKey), groups[g_idx].product_name, sizeof(groups[g_idx].product_name));
            trim_whitespace(groups[g_idx].product_name);
        }
        if (g_idx >= 0 && groups[g_idx].handle_count < MAX_GROUP_HANDLES) {
            int h = groups[g_idx].handle_count++;
            groups[g_idx].handles[h] = dev;
            groups[g_idx].max_out_len[h] = max_out;
        }
    }

    CFRunLoopRef rl = CFRunLoopGetCurrent();
    for (int g = 0; g < group_count; g++) {
        hidpp_group_t *grp = &groups[g];
        int opened[MAX_GROUP_HANDLES] = {0};
        int any_open = 0;
        for (int h = 0; h < grp->handle_count; h++) {
            if (IOHIDDeviceOpen(grp->handles[h], kIOHIDOptionsTypeNone) == kIOReturnSuccess) {
                opened[h] = 1;
                any_open = 1;
                IOHIDDeviceScheduleWithRunLoop(grp->handles[h], rl, kLumiHidppRunLoopMode);
                IOHIDDeviceRegisterInputReportCallback(
                    grp->handles[h],
                    grp->report_bufs[h],
                    sizeof(grp->report_bufs[h]),
                    hidpp_input_callback,
                    NULL
                );
            }
        }

        if (any_open) {
            int max_slots = 1;
            int is_bolt = 0;
            int is_recv = is_logitech_receiver(grp->product_id, grp->product_name, &max_slots, &is_bolt);

            for (int slot = 1; slot <= max_slots; slot++) {
                uint8_t dev_idx = is_recv ? (uint8_t)slot : 0xFF;
                char dev_name[128];
                dev_name[0] = '\0';
                int dev_kind = 0;
                int slot_paired = 0;

                if (is_recv) {
                    slot_paired = hidpp_read_receiver_slot_info(grp, slot, is_bolt, dev_name, sizeof(dev_name), &dev_kind);
                }

                int offline_flag = 0;
                int f1004 = hidpp_query_feature_index(grp, dev_idx, 0x1004, &offline_flag);
                if (!is_recv && offline_flag != 0 && dev_idx == 0xFF) {
                    /* Wired fallback devIndex 0x00 */
                    offline_flag = 0;
                    dev_idx = 0x00;
                    f1004 = hidpp_query_feature_index(grp, dev_idx, 0x1004, &offline_flag);
                }

                if (offline_flag == -1) {
                    /* Receiver explicitly reported no device paired on this slot */
                    continue;
                }

                if (offline_flag == 1) {
                    /* Wireless device is asleep; emit asleep record if slot is paired or slot 1 of dedicated Lightspeed receiver */
                    if (is_recv && (slot_paired || (slot == 1 && max_slots <= 2))) {
                        const char *final_name = dev_name[0]
                            ? dev_name
                            : logitech_friendly_name_for_pid(grp->product_id, grp->product_name);
                        char raw_key[96];
                        snprintf(raw_key, sizeof(raw_key), "logi:%04x:%04x:slot%d:%s", LOGITECH_VID, grp->product_id, slot, final_name);
                        jb_append_entry(
                            jb,
                            first_entry,
                            raw_key,
                            final_name,
                            guess_logitech_category(final_name, dev_kind),
                            "2.4g",
                            "asleep",
                            "hidpp_cached",
                            LOGITECH_VID,
                            grp->product_id,
                            -1,
                            0,
                            0
                        );
                    }
                    continue;
                }

                /* Device is awake: optionally read exact 0x0005 Device Name */
                int f_name = hidpp_query_feature_index(grp, dev_idx, 0x0005, NULL);
                if (f_name > 0) {
                    hidpp_read_device_name_20(grp, dev_idx, (uint8_t)f_name, dev_name, sizeof(dev_name), &dev_kind);
                }

                int pct = -1;
                int chg = 0;
                int mv = 0;
                const char *proto_used = "hidpp";
                hidpp_wait_ctx_t bw;

                if (f1004 > 0 && hidpp_exchange(grp, dev_idx, (uint8_t)f1004, 0x01, HIDPP_SW_ID, 0, 0, 0, 0.13, &bw)) {
                    if (lumi_hidpp_parse_battery(0x1004, &bw.reply[4], (int)bw.reply_len - 4, &pct, &chg, &mv)) {
                        proto_used = "hidpp_1004";
                    }
                }
                if (pct < 0) {
                    int f1000 = hidpp_query_feature_index(grp, dev_idx, 0x1000, NULL);
                    if (f1000 > 0 && hidpp_exchange(grp, dev_idx, (uint8_t)f1000, 0x00, HIDPP_SW_ID, 0, 0, 0, 0.13, &bw)) {
                        if (lumi_hidpp_parse_battery(0x1000, &bw.reply[4], (int)bw.reply_len - 4, &pct, &chg, &mv)) {
                            proto_used = "hidpp_1000";
                        }
                    }
                }
                if (pct < 0) {
                    int f1001 = hidpp_query_feature_index(grp, dev_idx, 0x1001, NULL);
                    if (f1001 > 0 && hidpp_exchange(grp, dev_idx, (uint8_t)f1001, 0x00, HIDPP_SW_ID, 0, 0, 0, 0.13, &bw)) {
                        if (lumi_hidpp_parse_battery(0x1001, &bw.reply[4], (int)bw.reply_len - 4, &pct, &chg, &mv)) {
                            proto_used = "hidpp_1001";
                        }
                    }
                }

                const char *final_name = dev_name[0]
                    ? dev_name
                    : logitech_friendly_name_for_pid(grp->product_id, grp->product_name);
                if (!is_recv) chg = 1; /* USB cable connected */
                char raw_key[96];
                snprintf(raw_key, sizeof(raw_key), "logi:%04x:%s", LOGITECH_VID, final_name);
                jb_append_entry(
                    jb,
                    first_entry,
                    raw_key,
                    final_name,
                    guess_logitech_category(final_name, dev_kind),
                    is_recv ? "2.4g" : "usb",
                    pct >= 0 ? "connected" : "asleep",
                    proto_used,
                    LOGITECH_VID,
                    grp->product_id,
                    pct,
                    chg,
                    mv
                );
            }
        }

        for (int h = 0; h < grp->handle_count; h++) {
            if (opened[h]) {
                IOHIDDeviceRegisterInputReportCallback(grp->handles[h], grp->report_bufs[h], sizeof(grp->report_bufs[h]), NULL, NULL);
                IOHIDDeviceUnscheduleFromRunLoop(grp->handles[h], rl, kLumiHidppRunLoopMode);
                IOHIDDeviceClose(grp->handles[h], kIOHIDOptionsTypeNone);
            }
        }
    }

    free(raw_devs);
    CFRelease(dev_set);
    CFRelease(mgr);
}

/* ==========================================================================
 * Channel B: Razer 90-byte USB Control Transfers (0x1532, Zero HID Open)
 * ========================================================================== */

static int razer_control_query(
    IOUSBDeviceInterface **dev,
    uint8_t tx_id,
    uint8_t cmd_id,
    uint16_t report_idx,
    uint8_t *out_resp90
) {
    uint8_t req_buf[90];
    lumi_razer_build_report(req_buf, tx_id, 0x07, cmd_id, 0x02);

    IOUSBDevRequest set_req;
    memset(&set_req, 0, sizeof(set_req));
    set_req.bmRequestType = 0x21; /* Host-to-device | Class | Interface */
    set_req.bRequest = 0x09;      /* HID_REQ_SET_REPORT */
    set_req.wValue = 0x0300;      /* Feature Report 0x00 */
    set_req.wIndex = report_idx;
    set_req.wLength = 90;
    set_req.pData = req_buf;

    if ((*dev)->DeviceRequest(dev, &set_req) != kIOReturnSuccess) {
        return 0;
    }

    for (int attempt = 0; attempt < 3; attempt++) {
        usleep(attempt == 0 ? 900 : 2200);
        memset(out_resp90, 0, 90);
        IOUSBDevRequest get_req;
        memset(&get_req, 0, sizeof(get_req));
        get_req.bmRequestType = 0xA1; /* Device-to-host | Class | Interface */
        get_req.bRequest = 0x01;      /* HID_REQ_GET_REPORT */
        get_req.wValue = 0x0300;
        get_req.wIndex = report_idx;
        get_req.wLength = 90;
        get_req.pData = out_resp90;

        if ((*dev)->DeviceRequest(dev, &get_req) != kIOReturnSuccess) {
            return 0;
        }
        if (out_resp90[0] != 0x01) { /* 0x01 = Busy */
            return 1;
        }
    }
    return 1;
}

static int is_razer_wireless_dongle(int pid, const char *name) {
    if (name) {
        if (
            strstr(name, "Dongle") || strstr(name, "Receiver") ||
            strstr(name, "HyperPolling") || strstr(name, "HyperSpeed") ||
            strstr(name, "2.4")
        ) {
            return 1;
        }
    }
    /* Known Razer wireless dongle PIDs (BlackWidow V4 Pro 75% wireless 0x02A6/0x02A7, HyperPolling 0x00B3, etc.) */
    if (pid == 0x02A6 || pid == 0x02A7 || pid == 0x00B3 || pid == 0x009F || pid == 0x00AA || pid == 0x00B7 || pid == 0x00C1) {
        return 1;
    }
    return 0;
}

static const char *guess_razer_category(int pid, const char *name) {
    if (pid >= 0x0200 && pid <= 0x02FF) return "keyboard";
    if (name && (strstr(name, "BlackWidow") || strstr(name, "Huntsman") || strstr(name, "DeathStalker") || strstr(name, "BWV4") || strstr(name, "Keyboard"))) {
        return "keyboard";
    }
    return "mouse";
}

static void collect_razer_usb(json_buf_t *jb, int *first_entry) {
    const char *usb_classes[] = { "IOUSBHostDevice", kIOUSBDeviceClassName };
    int seen_locs[16];
    int seen_count = 0;

    for (int c = 0; c < 2; c++) {
        CFMutableDictionaryRef matching = IOServiceMatching(usb_classes[c]);
        if (!matching) continue;
        io_iterator_t iter = 0;
        if (IOServiceGetMatchingServices(kIOMasterPortDefault, matching, &iter) != KERN_SUCCESS) {
            continue;
        }

        io_service_t svc;
        while ((svc = IOIteratorNext(iter)) != 0) {
            int vid = ioreg_get_int(svc, CFSTR("idVendor"), 0);
            int pid = ioreg_get_int(svc, CFSTR("idProduct"), 0);
            int loc = ioreg_get_int(svc, CFSTR("locationID"), 0);
            if (vid != RAZER_VID) {
                IOObjectRelease(svc);
                continue;
            }
            int dup = 0;
            for (int s = 0; s < seen_count; s++) {
                if (seen_locs[s] == loc && loc != 0) { dup = 1; break; }
            }
            if (dup) {
                IOObjectRelease(svc);
                continue;
            }
            if (seen_count < 16) seen_locs[seen_count++] = loc;

            char prod_name[128];
            ioreg_get_str(svc, CFSTR("USB Product Name"), prod_name, sizeof(prod_name));
            if (!prod_name[0]) {
                ioreg_get_str(svc, CFSTR("kUSBProductString"), prod_name, sizeof(prod_name));
            }
            trim_whitespace(prod_name);
            if (!prod_name[0]) {
                if (pid == 0x02A5 || pid == 0x02A6 || pid == 0x02A7) {
                    snprintf(prod_name, sizeof(prod_name), "Razer BlackWidow V4 Pro 75%%");
                } else {
                    snprintf(prod_name, sizeof(prod_name), "Razer Wireless Device");
                }
            }

            IOCFPlugInInterface **plug = NULL;
            SInt32 score = 0;
            if (IOCreatePlugInInterfaceForService(svc, kIOUSBDeviceUserClientTypeID, kIOCFPlugInInterfaceID, &plug, &score) == KERN_SUCCESS && plug) {
                IOUSBDeviceInterface **dev = NULL;
                if ((*plug)->QueryInterface(plug, CFUUIDGetUUIDBytes(kIOUSBDeviceInterfaceID), (LPVOID *)&dev) == S_OK && dev) {
                    const uint8_t tx_candidates[] = { 0x1F, 0x3F, 0xFF };
                    const uint16_t idx_candidates[] = { 0x00, 0x02, 0x01 };
                    int is_dongle = is_razer_wireless_dongle(pid, prod_name);
                    int battery = -1;
                    int charging = 0;
                    int asleep = 0;

                    for (int idx_i = 0; idx_i < 3 && battery < 0 && !asleep; idx_i++) {
                        uint16_t widx = idx_candidates[idx_i];
                        for (int t = 0; t < 3; t++) {
                            uint8_t tx = tx_candidates[t];
                            uint8_t resp[90];
                            if (!razer_control_query(dev, tx, 0x80, widx, resp)) continue;
                            int bval = -1;
                            int rc = lumi_razer_parse_battery_report(resp, 0x80, is_dongle, &bval);
                            if (rc == 1) {
                                battery = bval;
                                uint8_t c_resp[90];
                                if (razer_control_query(dev, tx, 0x84, widx, c_resp)) {
                                    int cval = 0;
                                    if (lumi_razer_parse_battery_report(c_resp, 0x84, is_dongle, &cval) == 1) {
                                        charging = cval;
                                    }
                                }
                                break;
                            } else if (rc == 0) {
                                asleep = 1;
                                break;
                            }
                        }
                    }
                    (*dev)->Release(dev);

                    if (battery >= 0 || asleep || is_dongle) {
                        if (!is_dongle && battery >= 0) charging = 1;
                        char raw_key[128];
                        snprintf(raw_key, sizeof(raw_key), "razer:%04x:%04x", RAZER_VID, pid);
                        jb_append_entry(
                            jb,
                            first_entry,
                            raw_key,
                            prod_name,
                            guess_razer_category(pid, prod_name),
                            is_dongle ? "2.4g" : "usb",
                            battery >= 0 ? "connected" : "asleep",
                            "razer_usb",
                            RAZER_VID,
                            pid,
                            battery,
                            charging,
                            0
                        );
                    }
                }
                (*plug)->Release(plug);
            }
            IOObjectRelease(svc);
        }
        IOObjectRelease(iter);
        if (seen_count > 0) break;
    }
}

/* ==========================================================================
 * Channel C: IORegistry BatteryPercent, Standard USB Power/Battery HID
 *            (UsagePage 0x84/0x85 or 0x06:0x20), & Read-Only Proprietary 2.4G
 * ========================================================================== */

static int is_proprietary_24g_dongle(int vid, const char *prod) {
    if (vid == APPLE_VID || vid == LOGITECH_VID || vid == RAZER_VID || vid == 0x054C) return 0;
    if (prod) {
        if (
            strstr(prod, "2.4G") || strstr(prod, "2.4g") ||
            strstr(prod, "Wireless Receiver") || strstr(prod, "AULA") ||
            strstr(prod, "F75") || strstr(prod, "Wireless Dongle")
        ) {
            return 1;
        }
    }
    /* Common closed 2.4G keyboard/mouse receiver silicon: SinoWealth, Compx, Telink, Royuan */
    if (vid == 0x258A || vid == 0x3554 || vid == 0x248A || vid == 0x320F) {
        return 1;
    }
    return 0;
}

static int read_standard_usb_hid_battery_element(io_service_t svc) {
    /* Called ONLY when PrimaryUsagePage is verified in {0x84, 0x85} or (0x06:0x20), NEVER 0x01 */
    IOHIDDeviceRef dev = IOHIDDeviceCreate(kCFAllocatorDefault, svc);
    if (!dev) return -1;
    int pct = -1;
    if (IOHIDDeviceOpen(dev, kIOHIDOptionsTypeNone) == kIOReturnSuccess) {
        CFArrayRef elems = IOHIDDeviceCopyMatchingElements(dev, NULL, kIOHIDOptionsTypeNone);
        if (elems) {
            CFIndex n = CFArrayGetCount(elems);
            for (CFIndex i = 0; i < n; i++) {
                IOHIDElementRef el = (IOHIDElementRef)CFArrayGetValueAtIndex(elems, i);
                uint32_t up = IOHIDElementGetUsagePage(el);
                uint32_t u  = IOHIDElementGetUsage(el);
                /* 0x85:0x65 RelativeStateOfCharge, 0x85:0x66 RemainingCapacity, 0x06:0x20 BatteryStrength */
                if ((up == 0x85 && (u == 0x65 || u == 0x66)) || (up == 0x06 && u == 0x20)) {
                    IOHIDValueRef val_ref = NULL;
                    if (IOHIDDeviceGetValue(dev, el, &val_ref) == kIOReturnSuccess && val_ref) {
                        CFIndex v = IOHIDValueGetIntegerValue(val_ref);
                        if (v >= 1 && v <= 100) {
                            pct = (int)v;
                            break;
                        }
                    }
                }
            }
            CFRelease(elems);
        }
        IOHIDDeviceClose(dev, kIOHIDOptionsTypeNone);
    }
    CFRelease(dev);
    return pct;
}

static void collect_ioreg_and_standard_hid(json_buf_t *jb, int *first_entry) {
    CFMutableDictionaryRef matching = IOServiceMatching(kIOHIDDeviceKey);
    if (!matching) return;
    io_iterator_t iter = 0;
    if (IOServiceGetMatchingServices(kIOMasterPortDefault, matching, &iter) != KERN_SUCCESS) {
        return;
    }

    int seen_keys[32][2];
    int seen_n = 0;
    int unsupported_24g_locs[16];
    char unsupported_24g_names[16][128];
    int unsupported_24g_vids[16];
    int unsupported_24g_pids[16];
    int unsupported_n = 0;

    io_service_t svc;
    while ((svc = IOIteratorNext(iter)) != 0) {
        int vid = ioreg_get_int(svc, CFSTR(kIOHIDVendorIDKey), 0);
        int pid = ioreg_get_int(svc, CFSTR(kIOHIDProductIDKey), 0);
        int loc = ioreg_get_int(svc, CFSTR(kIOHIDLocationIDKey), 0);
        int up  = ioreg_get_int(svc, CFSTR(kIOHIDPrimaryUsagePageKey), 0);
        int u   = ioreg_get_int(svc, CFSTR(kIOHIDPrimaryUsageKey), 0);

        char transport[64];
        char prod[128];
        ioreg_get_str(svc, CFSTR(kIOHIDTransportKey), transport, sizeof(transport));
        ioreg_get_str(svc, CFSTR(kIOHIDProductKey), prod, sizeof(prod));
        trim_whitespace(prod);

        /* Skip internal Apple trackpad/keyboard/sensors and Logitech/Razer USB already handled */
        if (
            strcmp(transport, "FIFO") == 0 || strcmp(transport, "SPU") == 0 ||
            strcmp(transport, "SPI") == 0  || strcmp(transport, "BTM") == 0 ||
            (vid == APPLE_VID && strstr(prod, "Internal") != NULL) ||
            (strcmp(transport, "USB") == 0 && (vid == LOGITECH_VID || vid == RAZER_VID))
        ) {
            IOObjectRelease(svc);
            continue;
        }

        /* 1. Read IORegistry BatteryPercent property directly (ZERO IOHIDDeviceOpen, 100% TCC-free) */
        int batt = ioreg_get_int(svc, CFSTR("BatteryPercent"), -1);

        /* 2. Standard USB HID Power/Battery collection (NEVER open UsagePage 0x01!) */
        if (batt < 0 && strcmp(transport, "USB") == 0 && up != 0x01) {
            if (up == 0x84 || up == 0x85 || (up == 0x06 && u == 0x20)) {
                batt = read_standard_usb_hid_battery_element(svc);
            }
        }

        if (batt >= 0 && batt <= 100) {
            int dup = 0;
            for (int s = 0; s < seen_n; s++) {
                if (seen_keys[s][0] == vid && seen_keys[s][1] == pid && vid != 0) {
                    dup = 1;
                    break;
                }
            }
            if (!dup && seen_n < 32) {
                seen_keys[seen_n][0] = vid;
                seen_keys[seen_n][1] = pid;
                seen_n++;

                const char *cat = "accessory";
                if (u == 0x06 || strstr(prod, "Keyboard") || strstr(prod, "75")) cat = "keyboard";
                else if (u == 0x02 || strstr(prod, "Mouse") || strstr(prod, "Trackpad")) cat = "mouse";
                else if (u == 0x05 || strstr(prod, "Controller")) cat = "gamepad";
                else if (strstr(prod, "Pencil")) cat = "stylus";

                const char *tr = "bt";
                if (strcmp(transport, "USB") == 0) tr = is_proprietary_24g_dongle(vid, prod) ? "2.4g" : "usb";
                else if (strstr(transport, "Low Energy") || strcmp(transport, "BLE") == 0) tr = "ble";

                char raw_key[128];
                snprintf(raw_key, sizeof(raw_key), "ioreg:%04x:%04x:%s", vid, pid, prod);
                jb_append_entry(
                    jb,
                    first_entry,
                    raw_key,
                    prod[0] ? prod : "Wireless Peripheral",
                    cat,
                    tr,
                    "connected",
                    "ioreg_hid",
                    vid,
                    pid,
                    batt,
                    0,
                    0
                );
            }
        } else if (strcmp(transport, "USB") == 0 && is_proprietary_24g_dongle(vid, prod)) {
            int known = 0;
            for (int k = 0; k < unsupported_n; k++) {
                if (unsupported_24g_locs[k] == loc && unsupported_24g_pids[k] == pid) {
                    known = 1;
                    break;
                }
            }
            if (!known && unsupported_n < 16) {
                unsupported_24g_locs[unsupported_n] = loc;
                unsupported_24g_vids[unsupported_n] = vid;
                unsupported_24g_pids[unsupported_n] = pid;
                snprintf(unsupported_24g_names[unsupported_n], sizeof(unsupported_24g_names[0]), "%s", prod[0] ? prod : "2.4G Wireless Receiver");
                unsupported_n++;
            }
        }

        IOObjectRelease(svc);
    }
    IOObjectRelease(iter);

    /* Emit read-only notice for closed proprietary 2.4G receivers that exposed no standard battery */
    for (int k = 0; k < unsupported_n; k++) {
        int already_has_batt = 0;
        for (int s = 0; s < seen_n; s++) {
            if (seen_keys[s][0] == unsupported_24g_vids[k] && seen_keys[s][1] == unsupported_24g_pids[k]) {
                already_has_batt = 1;
                break;
            }
        }
        if (already_has_batt) continue;
        char raw_key[128];
        snprintf(raw_key, sizeof(raw_key), "prop24g:%04x:%04x:%d", unsupported_24g_vids[k], unsupported_24g_pids[k], unsupported_24g_locs[k]);
        jb_append_entry(
            jb,
            first_entry,
            raw_key,
            unsupported_24g_names[k],
            "keyboard",
            "2.4g",
            "unsupported_24g",
            "proprietary_24g_readonly",
            unsupported_24g_vids[k],
            unsupported_24g_pids[k],
            -1,
            0,
            0
        );
    }
}

char *lumi_usb_hid_collect_json(void) {
    json_buf_t jb;
    jb_init(&jb);
    if (!jb.buf) return strdup("[]");

    jb_append(&jb, "[");
    int first = 1;
    collect_logitech_hidpp(&jb, &first);
    collect_razer_usb(&jb, &first);
    collect_ioreg_and_standard_hid(&jb, &first);
    jb_append(&jb, "]");
    return jb.buf;
}

/* ==========================================================================
 * Event-Driven USB Hotplug Watcher (Attach / Detach)
 * ========================================================================== */

static IONotificationPortRef g_usb_notify_port = NULL;
static io_iterator_t g_usb_added_iter = 0;
static io_iterator_t g_usb_removed_iter = 0;
static void (*g_usb_change_cb)(void) = NULL;

static void drain_usb_iter(io_iterator_t iter) {
    io_service_t svc;
    while ((svc = IOIteratorNext(iter)) != 0) {
        IOObjectRelease(svc);
    }
}

static void on_usb_hotplug_io(void *refCon, io_iterator_t iterator) {
    (void)refCon;
    drain_usb_iter(iterator);
    if (g_usb_change_cb) {
        g_usb_change_cb();
    }
}

void lumi_usb_hotplug_start(void (*on_change)(void)) {
    if (g_usb_notify_port) return;
    g_usb_change_cb = on_change;
    g_usb_notify_port = IONotificationPortCreate(kIOMasterPortDefault);
    if (!g_usb_notify_port) return;

    CFRunLoopSourceRef rls = IONotificationPortGetRunLoopSource(g_usb_notify_port);
    if (rls) {
        CFRunLoopAddSource(CFRunLoopGetMain(), rls, kCFRunLoopCommonModes);
    }

    CFMutableDictionaryRef match_add = IOServiceMatching("IOUSBHostDevice");
    if (match_add) {
        if (IOServiceAddMatchingNotification(
                g_usb_notify_port,
                kIOFirstMatchNotification,
                match_add,
                on_usb_hotplug_io,
                NULL,
                &g_usb_added_iter
            ) == KERN_SUCCESS) {
            drain_usb_iter(g_usb_added_iter);
        }
    }

    CFMutableDictionaryRef match_rem = IOServiceMatching("IOUSBHostDevice");
    if (match_rem) {
        if (IOServiceAddMatchingNotification(
                g_usb_notify_port,
                kIOTerminatedNotification,
                match_rem,
                on_usb_hotplug_io,
                NULL,
                &g_usb_removed_iter
            ) == KERN_SUCCESS) {
            drain_usb_iter(g_usb_removed_iter);
        }
    }
}

void lumi_usb_hotplug_stop(void) {
    g_usb_change_cb = NULL;
    if (g_usb_added_iter) {
        IOObjectRelease(g_usb_added_iter);
        g_usb_added_iter = 0;
    }
    if (g_usb_removed_iter) {
        IOObjectRelease(g_usb_removed_iter);
        g_usb_removed_iter = 0;
    }
    if (g_usb_notify_port) {
        IONotificationPortDestroy(g_usb_notify_port);
        g_usb_notify_port = NULL;
    }
}
