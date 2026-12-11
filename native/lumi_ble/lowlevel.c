/*
 * Adapted from BLEUnlock 1.12.2 (https://github.com/ts1/BLEUnlock)
 * Copyright (c) 2019-2022 Takeshi Sone (MIT License)
 * Modifications Copyright (c) 2026 Lumi Contributors (GPL-3.0-or-later)
 */

#include "lowlevel.h"
#include <CoreFoundation/CoreFoundation.h>
#include <IOKit/IOKitLib.h>
#include <IOKit/pwr_mgt/IOPMLib.h>
#include <Security/Security.h>
#include <dlfcn.h>
#include <stdbool.h>

void lumi_wake_display(void)
{
    static IOPMAssertionID assertionID = 0;
    IOPMAssertionDeclareUserActivity(CFSTR("Lumi"), kIOPMUserActiveLocal, &assertionID);
}

void lumi_sleep_display(void)
{
    io_registry_entry_t reg = IORegistryEntryFromPath(MACH_PORT_NULL, "IOService:/IOResources/IODisplayWrangler");
    if (reg) {
        IORegistryEntrySetCFProperty(reg, CFSTR("IORequestIdle"), kCFBooleanTrue);
        IOObjectRelease(reg);
    }
}

typedef int (*sac_lock_fn_t)(void);

int lumi_sac_lock_screen(void)
{
    static void *login_handle = NULL;
    static sac_lock_fn_t lock_fn = NULL;
    if (!lock_fn) {
        login_handle = dlopen("/System/Library/PrivateFrameworks/login.framework/login", RTLD_LAZY);
        if (login_handle) {
            lock_fn = (sac_lock_fn_t)dlsym(login_handle, "SACLockScreenImmediate");
        }
    }
    if (!lock_fn) {
        return -1;
    }
    return lock_fn();
}

typedef void (*mr_get_playing_fn_t)(dispatch_queue_t queue, void (^callback)(Boolean isPlaying));
typedef Boolean (*mr_send_cmd_fn_t)(int cmd, CFDictionaryRef userInfo);

static mr_get_playing_fn_t g_mr_get_playing = NULL;
static mr_send_cmd_fn_t g_mr_send_cmd = NULL;
static int g_mr_checked = 0;

static void ensure_media_remote(void)
{
    if (g_mr_checked) {
        return;
    }
    g_mr_checked = 1;
    void *handle = dlopen("/System/Library/PrivateFrameworks/MediaRemote.framework/MediaRemote", RTLD_LAZY);
    if (!handle) {
        return;
    }
    g_mr_get_playing = (mr_get_playing_fn_t)dlsym(handle, "MRMediaRemoteGetNowPlayingApplicationIsPlaying");
    g_mr_send_cmd = (mr_send_cmd_fn_t)dlsym(handle, "MRMediaRemoteSendCommand");
}

int lumi_media_remote_available(void)
{
    ensure_media_remote();
    return (g_mr_get_playing != NULL && g_mr_send_cmd != NULL) ? 1 : 0;
}

void lumi_media_remote_get_playing(dispatch_queue_t queue, void (^callback)(int supported, int is_playing))
{
    ensure_media_remote();
    if (!g_mr_get_playing) {
        callback(0, 0);
        return;
    }
    g_mr_get_playing(queue, ^(Boolean playing) {
        callback(1, playing ? 1 : 0);
    });
}

int lumi_media_remote_send_command(int command)
{
    ensure_media_remote();
    if (!g_mr_send_cmd) {
        return 0;
    }
    return g_mr_send_cmd(command, NULL) ? 1 : 0;
}

int lumi_keychain_get_user_interaction_allowed(int *out_allowed)
{
    Boolean allowed = true;
    OSStatus status = SecKeychainGetUserInteractionAllowed(&allowed);
    if (out_allowed) {
        *out_allowed = allowed ? 1 : 0;
    }
    return status == errSecSuccess ? 0 : (int)status;
}

int lumi_keychain_set_user_interaction_allowed(int allowed)
{
    OSStatus status = SecKeychainSetUserInteractionAllowed(allowed ? true : false);
    return status == errSecSuccess ? 0 : (int)status;
}
