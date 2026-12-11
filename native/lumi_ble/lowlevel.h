/*
 * Adapted from BLEUnlock 1.12.2 (https://github.com/ts1/BLEUnlock)
 * Copyright (c) 2019-2022 Takeshi Sone (MIT License)
 * Wireless HID++ / Razer USB / HID Battery extensions:
 * Copyright (c) 2026 Lumi Contributors (GPL-3.0-or-later)
 */

#ifndef LUMI_LOWLEVEL_H
#define LUMI_LOWLEVEL_H

#include <dispatch/dispatch.h>
#include <stdint.h>

void lumi_wake_display(void);
void lumi_sleep_display(void);
int lumi_sac_lock_screen(void);
int lumi_media_remote_available(void);
void lumi_media_remote_get_playing(dispatch_queue_t queue, void (^callback)(int supported, int is_playing));
int lumi_media_remote_send_command(int command);

/* Pure protocol helpers (also exported for unit tests via ctypes) */
int lumi_hidpp_voltage_to_percent(int millivolts, int is_charging);
int lumi_hidpp_parse_battery(
    uint16_t feature_id,
    const uint8_t *payload,
    int payload_len,
    int *out_percent,
    int *out_charging,
    int *out_voltage_mv
);
uint8_t lumi_razer_compute_crc(const uint8_t *report90);
void lumi_razer_build_report(
    uint8_t *out_report90,
    uint8_t transaction_id,
    uint8_t cmd_class,
    uint8_t cmd_id,
    uint8_t data_size
);
int lumi_razer_parse_battery_report(
    const uint8_t *resp90,
    uint8_t expected_cmd_id,
    int is_wireless_dongle,
    int *out_value
);

/* Multi-channel user-space USB/2.4G/IORegistry collector (zero Input Monitoring TCC) */
char *lumi_usb_hid_collect_json(void);
void lumi_usb_hotplug_start(void (*on_change)(void));
void lumi_usb_hotplug_stop(void);

/* Non-interactive file-keychain interaction toggle (deprecated in Swift, wrapped cleanly in C) */
int lumi_keychain_get_user_interaction_allowed(int *out_allowed);
int lumi_keychain_set_user_interaction_allowed(int allowed);

#endif
