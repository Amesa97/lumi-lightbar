/*
 * Adapted from BLEUnlock 1.12.2 (https://github.com/ts1/BLEUnlock)
 * Copyright (c) 2019-2022 Takeshi Sone (MIT License)
 * Modifications Copyright (c) 2026 Lumi Contributors (GPL-3.0-or-later)
 */

#ifndef LUMI_LOWLEVEL_H
#define LUMI_LOWLEVEL_H

#include <dispatch/dispatch.h>

void lumi_wake_display(void);
void lumi_sleep_display(void);
int lumi_sac_lock_screen(void);
int lumi_media_remote_available(void);
void lumi_media_remote_get_playing(dispatch_queue_t queue, void (^callback)(int supported, int is_playing));
int lumi_media_remote_send_command(int command);

/* Non-interactive file-keychain interaction toggle (deprecated in Swift, wrapped cleanly in C) */
int lumi_keychain_get_user_interaction_allowed(int *out_allowed);
int lumi_keychain_set_user_interaction_allowed(int allowed);

#endif
