/* Lumi v2.0 Menu Bar Popover Controller — Two Vivid Solid-Gradient Cards (光感 / 随身) */
(function () {
  "use strict";

  var params = new URLSearchParams(window.location.search);
  if (params.get("embed") === "1") {
    document.documentElement.classList.add("is-embed");
  }

  var I18n = window.LumiI18n;
  var Client = window.LumiClient;
  var state = null;
  var lang = "zh";
  var menuOpen = false;
  var retryingLamp = false;
  var dragging = {};
  var dragSeq = {};
  var debounceTimers = {};
  var toastTimer = null;
  var lastReportedHeight = 0;
  var deferredRefresh = false;

  function $(id) {
    return document.getElementById(id);
  }

  function t(key, vars) {
    return I18n.t(lang, key, vars);
  }

  function showToast(msg, isError, durationMs) {
    var el = $("popToast");
    if (!el || !msg) return;
    el.textContent = msg;
    el.classList.toggle("is-error", !!isError);
    el.classList.add("show");
    clearTimeout(toastTimer);
    var ms = durationMs != null ? durationMs : (isError || String(msg).length > 26 ? 4500 : 2400);
    toastTimer = setTimeout(function () {
      el.classList.remove("show");
    }, ms);
  }

  function formatUptime(sec) {
    if (sec == null || typeof sec !== "number" || !Number.isFinite(sec) || sec <= 0) return "";
    if (sec >= 3600) {
      return (sec / 3600).toFixed(1) + (lang === "en" ? " h" : " 小时");
    }
    return Math.max(1, Math.floor(sec / 60)) + (lang === "en" ? " min" : " 分钟");
  }

  function formatLanProbeFeedback(r) {
    if (r.online) return { msg: t("retry_ok_toast"), isError: false };
    if (r.found || r.lan_rpc_unresponsive) {
      var u = formatUptime(r.lan_uptime_seconds);
      return {
        msg: u ? t("retry_rpc_uptime_toast", { uptime: u }) : t("retry_rpc_toast"),
        isError: true,
      };
    }
    return { msg: t("retry_notfound_toast"), isError: true };
  }

  function isAnyDragging() {
    return Object.keys(dragging).some(function (k) { return !!dragging[k]; });
  }

  function flushDeferredRefresh() {
    if (deferredRefresh && !Client.isBusy() && !isAnyDragging()) {
      deferredRefresh = false;
      fetchState();
    }
  }

  function requestRefresh() {
    if (Client.isBusy() || isAnyDragging()) {
      deferredRefresh = true;
      return;
    }
    deferredRefresh = false;
    fetchState();
  }

  function debounce(key, ms, fn) {
    clearTimeout(debounceTimers[key]);
    debounceTimers[key] = setTimeout(fn, ms);
  }

  function resolveTheme(s) {
    var pref = (s && (s.ui_theme || s.theme)) || "auto";
    if (pref === "dark" || pref === "light") return pref;
    if (s && (s.resolved_theme === "dark" || s.resolved_theme === "light")) {
      return s.resolved_theme;
    }
    return window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches
      ? "dark"
      : "light";
  }

  if (window.matchMedia) {
    var mq = window.matchMedia("(prefers-color-scheme: dark)");
    if (mq && typeof mq.addEventListener === "function") {
      mq.addEventListener("change", function () {
        if (state) {
          document.documentElement.setAttribute("data-theme", resolveTheme(state));
        }
      });
    }
  }

  function hasPrimaryDevice(s) {
    return !!(s && (s.did || s.primary_device));
  }

  /* 灯具回应心跳但不回执指令时，最后一次发出的开/关只能算“未确认”，用于界面展示与下一次切换方向 */
  function effectivePower(s) {
    if (s.last_known_power === true || s.last_known_power === false) return s.last_known_power;
    var u = s.unconfirmed_power;
    return u && typeof u.power === "boolean" ? u.power : null;
  }

  function canBlindControl(s) {
    return hasPrimaryDevice(s) && s.device_online !== true && !!s.lan_rpc_unresponsive;
  }

  function unconfirmedBanner(s) {
    var u = s.unconfirmed_power;
    var base = (!u || typeof u.power !== "boolean")
      ? t("lamp_rpc_unresponsive_short")
      : t("lamp_unconfirmed_banner", {
          time: u.time || "",
          action: t(u.power ? "word_turn_on" : "word_turn_off"),
        });
    var up = formatUptime(s.lan_uptime_seconds);
    return up ? (base + " · " + t("lamp_uptime_tag", { uptime: up })) : base;
  }

  function getAmbientLux(s) {
    if (!s) return null;
    if (s.ambient_lux != null && Number.isFinite(Number(s.ambient_lux))) {
      return Number(s.ambient_lux);
    }
    if (s.last_lux != null && Number.isFinite(Number(s.last_lux))) {
      return Number(s.last_lux);
    }
    return null;
  }

  function updateSliderFill(el, forceEmpty) {
    if (!el || !el.style || typeof el.style.setProperty !== "function") return;
    if (forceEmpty) {
      el.style.setProperty("--pct", "0%");
      return;
    }
    var rawMin = el.min !== undefined && el.min !== "" ? el.min : (el.getAttribute ? el.getAttribute("min") : null);
    var rawMax = el.max !== undefined && el.max !== "" ? el.max : (el.getAttribute ? el.getAttribute("max") : null);
    var min = rawMin != null && rawMin !== "" ? Number(rawMin) : 0;
    var max = rawMax != null && rawMax !== "" ? Number(rawMax) : 100;
    var val = Number(el.value);
    if (!Number.isFinite(min)) min = 0;
    if (!Number.isFinite(max) || max <= min) max = min + 100;
    if (!Number.isFinite(val)) val = min;
    var pct = Math.max(0, Math.min(100, ((val - min) / (max - min)) * 100));
    el.style.setProperty("--pct", pct.toFixed(1) + "%");
  }

  function getFocusTargetMinutes(s) {
    var focus = (s && s.focus) || {};
    var raw = Number(focus.target_minutes || focus.default_minutes || (s && s.focus_default_minutes) || 25);
    if (!Number.isFinite(raw) || raw <= 0) return 25;
    return Math.max(5, Math.min(240, Math.round(raw)));
  }

  function reportHeight(force) {
    var root = $("popRoot");
    if (!root) return;
    var rawH = Math.ceil(root.getBoundingClientRect().height || root.scrollHeight || 0);
    var minMenuH = 0;
    if (menuOpen) {
      var menuEl = $("popMoreMenu");
      var menuRect = menuEl && !menuEl.hidden && menuEl.getBoundingClientRect ? menuEl.getBoundingClientRect() : null;
      minMenuH = Math.max(310, menuRect && menuRect.bottom > 0 ? Math.ceil(menuRect.bottom + 12) : 0);
    }
    var h = Math.ceil(Math.max(rawH, minMenuH));
    if (h > 140 && (force || Math.abs(h - lastReportedHeight) >= 2)) {
      lastReportedHeight = h;
      Client.post("/api/action", { action: "popover_resize", height: h }).catch(function () {});
    }
  }

  function getMoreMenuItems() {
    var menu = $("popMoreMenu");
    if (!menu) return [];
    return Array.prototype.slice.call(menu.querySelectorAll(".pop-menu-item")).filter(function (el) {
      return !el.hidden && !el.disabled;
    });
  }

  function openMoreMenu(focusLast) {
    menuOpen = true;
    $("popMoreMenu").hidden = false;
    $("popMoreBtn").setAttribute("aria-expanded", "true");
    reportHeight(true);
    var items = getMoreMenuItems();
    var target = focusLast ? items[items.length - 1] : (items[0] || $("moreDashBtn") || $("moreRulesBtn"));
    if (target && typeof target.focus === "function") target.focus();
  }

  function closeMoreMenu(restoreFocus) {
    if (!menuOpen) return;
    menuOpen = false;
    $("popMoreMenu").hidden = true;
    $("popMoreBtn").setAttribute("aria-expanded", "false");
    reportHeight(true);
    if (restoreFocus) $("popMoreBtn").focus();
  }

  function applyStaticI18n() {
    document.documentElement.lang = lang === "en" ? "en" : "zh-CN";
    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      var key = el.getAttribute("data-i18n");
      if (key) el.textContent = t(key);
    });
    document.querySelectorAll("[data-i18n-aria]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-aria");
      if (key) el.setAttribute("aria-label", t(key));
    });
    document.querySelectorAll("[data-i18n-title]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-title");
      if (key) el.setAttribute("title", t(key));
    });
    $("popMoreBtn").setAttribute("aria-label", t("pop_more_aria"));
  }

  function apiHeaders() {
    return { "X-LightBar-Token": window.__LIGHTBAR_TOKEN__ || "" };
  }

  async function fetchState() {
    try {
      var resp = await fetch("/api/state", {
        headers: apiHeaders(),
        cache: "no-store",
      });
      if (!resp.ok) return;
      var data = await resp.json();
      if (data && data.ok !== false) {
        state = data;
        render(state);
      }
    } catch (_) {}
  }

  async function saveConfig(patch) {
    try {
      var res = await Client.post("/api/config", patch);
      if (res && res.state) {
        state = res.state;
        render(state);
      } else {
        await fetchState();
      }
    } catch (_) {
      if (state) render(state);
    }
  }

  async function runAction(payload) {
    try {
      var res = await Client.post("/api/action", payload);
      if (res && res.state) {
        state = res.state;
        render(state);
      } else {
        if (res && res.update && state) {
          state.update = res.update;
          render(state);
        }
        await fetchState();
      }
      return res;
    } catch (_) {
      if (state) render(state);
      return null;
    }
  }

  function formatClock(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    var m = Math.floor(s / 60);
    var r = s % 60;
    return (m < 10 ? "0" : "") + m + ":" + (r < 10 ? "0" : "") + r;
  }

  function normalizeVerTag(raw) {
    if (!raw) return "";
    var cleaned = String(raw).trim().replace(/^[vV]/, "");
    return cleaned ? "v" + cleaned : "";
  }

  function calcUpdatePercent(u) {
    if (!u) return 0;
    var st = u.state || "idle";
    if (st === "verifying" || st === "ready" || st === "installing") return 100;
    var p = Number(u.progress);
    if (Number.isFinite(p) && p > 1) return Math.min(100, Math.max(0, Math.round(p)));
    if (Number.isFinite(p) && p > 0) return Math.min(100, Math.max(0, Math.round(p * 100)));
    var tot = Number(u.total_bytes || 0);
    var done = Number(u.downloaded_bytes || 0);
    if (tot > 0 && done > 0) return Math.min(100, Math.max(0, Math.round((done / tot) * 100)));
    return 0;
  }

  function handleRetry() {
    if (retryingLamp) return;
    retryingLamp = true;
    if (state) render(state);
    Client.post("/api/action", { action: "lan_scan" })
      .then(function (r) {
        if (r && r.state) state = r.state;
        if (!r) return;
        var fb = formatLanProbeFeedback(r);
        showToast(fb.msg, fb.isError);
      })
      .catch(function () {})
      .finally(function () {
        retryingLamp = false;
        if (state) render(state);
        fetchState();
      });
  }

  function openDashboardTab(tab) {
    closeMoreMenu(false);
    Client.post("/api/action", { action: "open_dashboard", tab: tab || null }).catch(function () {});
  }

  function render(s) {
    if (!s) return;
    lang = I18n.resolveLang(s);
    document.documentElement.setAttribute("data-theme", resolveTheme(s));
    applyStaticI18n();

    var hasPrimary = hasPrimaryDevice(s);
    var checking = hasPrimary && s.device_online === null;
    var online = hasPrimary && s.device_online === true;
    var powerVal = s.last_known_power;
    var poweredOn = online && powerVal === true;
    var poweredOff = online && powerVal === false;
    var stateUnknown = online && powerVal !== true && powerVal !== false;
    var canTune = online && powerVal === true;
    var rhythm = s.rhythm || {};
    var rhythmOn = rhythm.enabled != null ? !!rhythm.enabled : !!s.rhythm_enabled;
    var ble = s.ble || {};
    var focus = s.focus || {};
    var brk = s.break_reminder || s.eye_break || {};
    var signedIn = !!(s.has_credentials || s.mijia_signed_in);
    var curLux = getAmbientLux(s);
    var focusMin = getFocusTargetMinutes(s);

    /* 1. Header More Menu Dynamic Items */
    var bleRoleBtn = $("moreBleRoleSwitchBtn");
    if (bleRoleBtn) {
      if (ble.enabled && ble.device_uuid && ble.backup_device_uuid) {
        var sessRole = ble.session_device_role || ble.active_device_role || "none";
        var isBakSess = sessRole === "backup";
        bleRoleBtn.hidden = false;
        bleRoleBtn.textContent = isBakSess ? t("pop_more_use_primary") : t("pop_more_use_backup");
        bleRoleBtn.setAttribute("data-target-role", isBakSess ? "auto" : "backup");
      } else {
        bleRoleBtn.hidden = true;
      }
    }

    var thPref = s.ui_theme || s.theme || "auto";
    var thLabel = thPref === "dark" ? t("theme_dark") : (thPref === "light" ? t("theme_light") : t("theme_auto"));
    $("moreThemeBtn").textContent = t("pop_more_theme", { theme: thLabel });

    /* 2. Card 1 — 光感: Title Tooltip, Power Toggle & Contextual Banner */
    var lampDisplayName = hasPrimary
      ? (s.model_label || s.device_name || (s.primary_device && (s.primary_device.name || s.primary_device.model_label)) || t("primary_card_default"))
      : t("no_device");
    var glowBtn = $("popGlowOpenBtn");
    if (glowBtn) {
      var tipParts = [lampDisplayName];
      if (curLux != null) tipParts.push(t("splash_lux", { lux: Math.round(curLux) }));
      glowBtn.setAttribute("title", tipParts.join(" · "));
    }

    var popCard = $("popLampCard");
    var pwrBtn = $("popPowerBtn");
    var blind = canBlindControl(s);
    var shownOn = poweredOn || (blind && effectivePower(s) === true);
    if (popCard) popCard.classList.toggle("is-lit", !!(online && shownOn));
    pwrBtn.disabled = !(online || blind);
    pwrBtn.classList.toggle("is-on", shownOn);
    pwrBtn.classList.toggle("is-unconfirmed", blind);
    pwrBtn.setAttribute("aria-pressed", String(shownOn));
    if (!hasPrimary) {
      $("popPowerLabel").textContent = t("pop_power_disconnected");
    } else {
      $("popPowerLabel").textContent = shownOn ? t("splash_lamp_on") : t("splash_lamp_off");
    }

    var banner = $("popBanner");
    var bDot = $("popBannerDot");
    var bText = $("popBannerText");
    var bBtn = $("popBannerBtn");
    bDot.className = "pop-banner-dot";
    bBtn.disabled = false;
    bBtn.setAttribute("aria-busy", "false");

    if (!hasPrimary) {
      banner.hidden = false;
      bText.textContent = t("setup_needed_title");
      bBtn.textContent = signedIn ? t("pick_device") : t("go_setup");
      bBtn.onclick = function () { openDashboardTab("devices"); };
    } else if (checking) {
      banner.hidden = false;
      bText.textContent = t("lamp_checking");
      bBtn.textContent = retryingLamp ? t("retrying_btn") : t("sync_now");
      bBtn.disabled = retryingLamp;
      bBtn.onclick = handleRetry;
    } else if (s.away_from_lan) {
      banner.hidden = false;
      bText.textContent = t("lan_paused_notice");
      bBtn.textContent = retryingLamp ? t("retrying_btn") : t("retry_btn");
      bBtn.disabled = retryingLamp;
      bBtn.setAttribute("aria-busy", String(retryingLamp));
      bBtn.onclick = handleRetry;
    } else if (!online) {
      banner.hidden = false;
      bDot.classList.add("offline");
      if (s.lan_rpc_unresponsive) {
        bText.textContent = unconfirmedBanner(s);
      } else {
        bText.textContent = s.last_online_time
          ? t("lamp_offline_last", { time: s.last_online_time })
          : t("lamp_offline");
      }
      bBtn.textContent = retryingLamp ? t("retrying_btn") : t("retry_btn");
      bBtn.disabled = retryingLamp;
      bBtn.setAttribute("aria-busy", String(retryingLamp));
      bBtn.onclick = handleRetry;
    } else if (s.return_unlock_required) {
      banner.hidden = false;
      bText.textContent = s.clamshell_closed && !s.clamshell_mode_enabled
        ? t("clamshell_closed_blocked_note")
        : t("return_unlock_required_note");
      bBtn.textContent = retryingLamp ? t("retrying_btn") : t("retry_btn");
      bBtn.disabled = retryingLamp;
      bBtn.setAttribute("aria-busy", String(retryingLamp));
      bBtn.onclick = handleRetry;
    } else if (stateUnknown) {
      banner.hidden = false;
      bText.textContent = t("lamp_state_unknown_sync");
      bBtn.textContent = t("sync_now");
      bBtn.onclick = function () { runAction({ action: "sync_state" }); };
    } else if (ble.enabled && ble.auto_unlock_enabled && !ble.accessibility_trusted) {
      banner.hidden = false;
      bText.textContent = t("ax_unlock_notice");
      bBtn.textContent = t("go_settings");
      bBtn.onclick = function () { openDashboardTab("proximity"); };
    } else if (ble.enabled && ble.auto_unlock_enabled && ble.has_password && ble.password_readable === false) {
      banner.hidden = false;
      bText.textContent = t("keychain_resave_notice");
      bBtn.textContent = t("go_settings");
      bBtn.onclick = function () { openDashboardTab("proximity"); };
    } else {
      banner.hidden = true;
    }

    /* 3. Card 1 Sliders */
    var supportsDim = !hasPrimary || s.supports_brightness !== false;
    var supportsCt = !hasPrimary || s.supports_color_temp !== false;
    $("popSlidersWrap").hidden = !hasPrimary || !!(!supportsDim && !supportsCt);
    $("popSlidersWrap").classList.toggle("is-muted", !canTune);

    var bBlock = $("popBrightBlock");
    var bSlider = $("popBrightSlider");
    bBlock.hidden = !supportsDim;
    bSlider.disabled = !canTune;
    var rawB = s.last_known_brightness;
    var hasKnownB = rawB != null && Number.isFinite(Number(rawB));
    bBlock.classList.toggle("is-unknown", !hasKnownB);
    if (!dragging.bright) {
      if (hasKnownB) {
        bSlider.value = String(rawB);
        $("popBrightVal").textContent = online
          ? Math.round(Number(rawB)) + "%"
          : t("last_reading", { val: Math.round(Number(rawB)) + "%" });
        updateSliderFill(bSlider, false);
      } else {
        $("popBrightVal").textContent = "—";
        updateSliderFill(bSlider, true);
      }
    }

    var ctMin = Number(s.color_temp_min || 2700);
    var ctMax = Number(s.color_temp_max || 6500);
    var ctBlock = $("popCtBlock");
    var ctSlider = $("popCtSlider");
    ctBlock.hidden = !supportsCt;
    ctSlider.min = String(ctMin);
    ctSlider.max = String(ctMax);
    ctSlider.disabled = !canTune;

    var rawCt = s.last_known_color_temp;
    var hasKnownCt = rawCt != null && Number.isFinite(Number(rawCt));
    ctBlock.classList.toggle("is-unknown", !hasKnownCt);
    if (!dragging.ct) {
      if (hasKnownCt) {
        ctSlider.value = String(rawCt);
        $("popCtVal").textContent = online
          ? Math.round(Number(rawCt)) + "K"
          : t("last_reading", { val: Math.round(Number(rawCt)) + "K" });
        updateSliderFill(ctSlider, false);
      } else {
        $("popCtVal").textContent = "—";
        updateSliderFill(ctSlider, true);
      }
    }

    /* 4. Card 1 Quick Pills (Auto, Ambient, Rhythm, Focus + Restore / Stop / Eye-Break) */
    var pPower = $("popAutoPowerBtn");
    var pAmb = $("popAutoAmbientBtn");
    var pRhy = $("popAutoRhythmBtn");
    pPower.classList.toggle("active", !!s.auto_enabled);
    pPower.setAttribute("aria-pressed", String(!!s.auto_enabled));
    pAmb.classList.toggle("active", !!s.auto_brightness_enabled);
    pAmb.setAttribute("aria-pressed", String(!!s.auto_brightness_enabled));
    pRhy.classList.toggle("active", rhythmOn);
    pRhy.setAttribute("aria-pressed", String(rhythmOn));

    var fPhase = focus.state || focus.phase || "idle";
    var fPill = $("popFocusPillBtn");
    var fLabel = $("popFocusLabel");
    var fClock = $("popFocusClock");
    var fStop = $("popFocusStopBtn");
    var fActive = fPhase !== "idle";
    fPill.classList.toggle("active", fActive);
    fPill.setAttribute("aria-pressed", String(fActive));
    fStop.hidden = !fActive;

    if (!fActive) {
      fLabel.textContent = t("pop_focus_pill_idle", { min: focusMin });
      fClock.hidden = true;
      fPill.setAttribute("title", t("focus_start_btn"));
    } else if (fPhase === "resting") {
      fLabel.textContent = t("pop_rest_word");
      fClock.hidden = false;
      fClock.textContent = formatClock(focus.rest_remaining_seconds);
      fPill.setAttribute("title", t("focus_state_resting"));
    } else if (fPhase === "paused_manual" || fPhase === "waiting_resume" || fPhase === "paused_away") {
      fLabel.textContent = t("pop_focus_paused_word");
      fClock.hidden = false;
      fClock.textContent = formatClock(focus.remaining_seconds);
      fPill.setAttribute("title", t("pop_focus_resume"));
    } else {
      fLabel.textContent = t("pop_focus_word");
      fClock.hidden = false;
      fClock.textContent = formatClock(focus.remaining_seconds);
      fPill.setAttribute("title", t("pop_focus_pause"));
    }

    var restBtn = $("popRestoreBtn");
    var anyAuto = !!(s.auto_brightness_enabled || rhythmOn);
    var inGrace = !!(rhythm.manual_grace || rhythm.manual_grace_active);
    var graceSec = Number(rhythm.grace_remaining_seconds || 0);
    var hasGrace = !!(rhythmOn && inGrace && graceSec > 0);
    if (!hasPrimary || checking || !online || stateUnknown || poweredOff) {
      restBtn.hidden = true;
    } else if (s.manual_brightness_override) {
      restBtn.hidden = !anyAuto;
    } else if (hasGrace) {
      restBtn.hidden = false;
    } else {
      restBtn.hidden = true;
    }

    var brkResting = !!(brk.enabled && brk.phase === "resting");
    $("popBreakStrip").hidden = !brkResting;
    if (brkResting) {
      $("popBreakText").textContent = t("pop_break_resting", {
        sec: Math.ceil(Number(brk.rest_remaining_seconds || 0)),
      });
    }

    /* 5. Card 2 — 随身 (BLE Presence & Lock/Unlock Card) */
    var hasBleDev = !!(ble.device_uuid || ble.selected_id || ble.backup_device_uuid);
    var presStage = ble.stage_presence || {};
    var isNearby = !!(hasBleDev && ble.enabled && !ble.paused && presStage.nearby);
    var guardWrap = $("popGuardStatusWrap");
    var guardDot = $("popGuardStatusDot");
    var guardPill = $("popGuardStatusPill");
    if (guardWrap) guardWrap.classList.toggle("is-near", isNearby);
    if (guardDot) guardDot.classList.toggle("is-near", isNearby);
    if (guardPill) {
      guardPill.className = "pop-guard-status";
      if (!hasBleDev) {
        guardPill.textContent = t("pop_guard_unpaired");
      } else if (!ble.enabled) {
        guardPill.textContent = t("splash_ble_off");
      } else if (ble.paused) {
        guardPill.textContent = t("splash_ble_paused");
        guardPill.classList.add("is-paused");
      } else if (isNearby) {
        guardPill.textContent = t("splash_ble_near");
        guardPill.classList.add("is-near");
      } else {
        guardPill.textContent = t("splash_ble_away");
      }
    }

    var guardSub = $("popGuardSub");
    if (guardSub) {
      if (!hasBleDev) {
        guardSub.textContent = t("pop_guard_unbound_sub");
      } else {
        var sessRoleNow = ble.session_device_role || ble.active_device_role || "none";
        var bleDevName = (sessRoleNow === "backup" && ble.backup_device_uuid)
          ? (ble.active_device_name || ble.backup_device_name || ble.device_name || "")
          : (ble.active_device_name || ble.device_name || ble.backup_device_name || "");
        var subParts = [bleDevName || t("ble_unnamed_device")];
        if (ble.rssi != null && Number.isFinite(Number(ble.rssi))) {
          subParts.push(Math.round(Number(ble.rssi)) + " dBm");
        }
        if (ble.auto_lock_enabled) {
          subParts.push(t("splash_lock_delay", { sec: Number(ble.lock_delay || 5) }));
        }
        if (subParts.length === 1) {
          subParts.push(t(ble.enabled ? (ble.paused ? "splash_ble_paused" : "splash_ble_ready") : "splash_ble_off"));
        }
        guardSub.textContent = subParts.join(" · ");
      }
    }

    var popUnlockBtn = $("popBleUnlockBtn");
    if (popUnlockBtn) {
      var unlOn = !!(ble.enabled && ble.auto_unlock_enabled);
      popUnlockBtn.classList.toggle("active", unlOn);
      popUnlockBtn.setAttribute("aria-pressed", String(unlOn));
    }
    var popLockBtn = $("popBleLockBtn");
    if (popLockBtn) {
      var lckOn = !!(ble.enabled && ble.auto_lock_enabled);
      popLockBtn.classList.toggle("active", lckOn);
      popLockBtn.setAttribute("aria-pressed", String(lckOn));
    }

    var pauseBtn = $("popBlePauseBtn");
    if (pauseBtn) {
      if (!ble.enabled) {
        pauseBtn.textContent = t("pop_ble_enable");
        pauseBtn.classList.remove("active");
        pauseBtn.setAttribute("aria-pressed", "false");
      } else if (ble.paused) {
        pauseBtn.textContent = t("splash_ble_paused");
        pauseBtn.classList.add("active");
        pauseBtn.setAttribute("aria-pressed", "true");
      } else {
        pauseBtn.textContent = t("pop_ble_pause");
        pauseBtn.classList.remove("active");
        pauseBtn.setAttribute("aria-pressed", "false");
      }
    }

    /* 6. Card 3 — Auto-Update Bottom Card */
    var upd = s.update || {};
    var uState = upd.state || "idle";
    var updBar = $("popUpdateBar");
    var updText = $("popUpdateText");
    var updBtn = $("popUpdateBtn");
    if (updBar && updText && updBtn) {
      var showUpd = uState === "ready" || uState === "available" || uState === "downloading";
      updBar.hidden = !showUpd;
      if (showUpd) {
        var latestVer = normalizeVerTag(upd.latest_version) || normalizeVerTag(s.version) || "v2.1.2";
        var canInst = uState === "ready" && !!upd.can_install;
        if (uState === "ready") {
          updText.textContent = t(canInst ? "pop_update_ready" : "pop_update_downloaded", { ver: latestVer });
        } else if (uState === "downloading") {
          updText.textContent = t("pop_update_downloading", { ver: latestVer, pct: calcUpdatePercent(upd) });
        } else {
          updText.textContent = t("pop_update_available", { ver: latestVer });
        }
        updBtn.textContent = t(canInst ? "update_btn_install" : "pop_update_view");
        updBtn.setAttribute("data-update-mode", canInst ? "install" : "view");
      }
    }

    setTimeout(function () {
      document.documentElement.classList.add("is-ready");
      reportHeight(false);
    }, 0);
  }

  function bindLiveSlider(opts) {
    var el = $(opts.id);
    if (!el) return;
    function abortDrag() {
      clearTimeout(debounceTimers[opts.debounceKey]);
      dragging[opts.dragKey] = false;
      if (typeof flushDeferredRefresh === "function") {
        flushDeferredRefresh();
      }
    }
    function commit(val) {
      if (opts.guard && !opts.guard()) {
        abortDrag();
        return;
      }
      var seq = (dragSeq[opts.dragKey] || 0) + 1;
      dragSeq[opts.dragKey] = seq;
      Client.post(opts.endpoint, opts.payload(val))
        .then(function (r) {
          if (r && r.state && seq === dragSeq[opts.dragKey]) {
            state = r.state;
          }
        })
        .catch(function () {})
        .finally(function () {
          if (seq === dragSeq[opts.dragKey]) {
            dragging[opts.dragKey] = false;
            if (!isAnyDragging()) {
              if (Client.isBusy()) {
                deferredRefresh = true;
              } else {
                deferredRefresh = false;
                fetchState();
              }
            }
          }
        });
    }
    el.addEventListener("input", function (e) {
      if (opts.guard && !opts.guard()) {
        abortDrag();
        return;
      }
      dragging[opts.dragKey] = true;
      dragSeq[opts.dragKey] = (dragSeq[opts.dragKey] || 0) + 1;
      var v = Number(e.target.value);
      updateSliderFill(el, false);
      opts.onInput(v);
      debounce(opts.debounceKey, 180, function () {
        if (opts.guard && !opts.guard()) {
          abortDrag();
          return;
        }
        commit(v);
      });
    });
    el.addEventListener("change", function (e) {
      if (opts.guard && !opts.guard()) {
        abortDrag();
        return;
      }
      clearTimeout(debounceTimers[opts.debounceKey]);
      var v = Number(e.target.value);
      updateSliderFill(el, false);
      opts.onInput(v);
      commit(v);
    });
  }

  function bindEvents() {
    Client.configure({
      onError: function (err) {
        showToast(t("err_action_failed", { msg: err && err.message ? err.message : t("err_unknown") }), true);
      },
      onNotice: function (msg) {
        showToast(msg);
      },
      onBusy: function (busy) {
        if (!busy) flushDeferredRefresh();
      },
    });

    /* Console Entries: Header Brand, Module Headers & More Menu */
    if ($("popBrandBtn")) {
      $("popBrandBtn").addEventListener("click", function () {
        openDashboardTab(null);
      });
      $("popBrandBtn").addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          openDashboardTab(null);
        }
      });
    }
    $("moreDashBtn").addEventListener("click", function () {
      openDashboardTab(null);
    });
    if ($("footDashBtn")) {
      $("footDashBtn").addEventListener("click", function () {
        openDashboardTab(null);
      });
    }
    if ($("popGlowOpenBtn")) {
      $("popGlowOpenBtn").addEventListener("click", function () {
        openDashboardTab("lighting");
      });
    }
    if ($("popGuardOpenBtn")) {
      $("popGuardOpenBtn").addEventListener("click", function () {
        openDashboardTab("proximity");
      });
    }

    /* More Menu & Keyboard Navigation */
    $("popMoreBtn").addEventListener("click", function (ev) {
      ev.stopPropagation();
      if (menuOpen) closeMoreMenu(false);
      else openMoreMenu(false);
    });
    $("popMoreBtn").addEventListener("keydown", function (ev) {
      if (ev.key === "ArrowDown") {
        ev.preventDefault();
        ev.stopPropagation();
        openMoreMenu(false);
      } else if (ev.key === "ArrowUp") {
        ev.preventDefault();
        ev.stopPropagation();
        openMoreMenu(true);
      }
    });

    document.addEventListener("click", function (ev) {
      if (menuOpen && !$("popMoreWrap").contains(ev.target)) {
        closeMoreMenu(false);
      }
    });

    document.addEventListener("keydown", function (ev) {
      if (menuOpen) {
        var items = getMoreMenuItems();
        if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
          if (items.length > 0) {
            ev.preventDefault();
            var idx = items.indexOf(document.activeElement);
            var delta = ev.key === "ArrowDown" ? 1 : -1;
            var nextIdx = idx < 0
              ? (ev.key === "ArrowDown" ? 0 : items.length - 1)
              : (idx + delta + items.length) % items.length;
            items[nextIdx].focus();
          }
          return;
        }
        if (ev.key === "Home") {
          if (items.length > 0) {
            ev.preventDefault();
            items[0].focus();
          }
          return;
        }
        if (ev.key === "End") {
          if (items.length > 0) {
            ev.preventDefault();
            items[items.length - 1].focus();
          }
          return;
        }
        if (ev.key === "Tab") {
          closeMoreMenu(false);
          return;
        }
      }
      if (ev.key === "Escape") {
        if (menuOpen) {
          ev.preventDefault();
          closeMoreMenu(true);
        } else {
          Client.post("/api/action", { action: "close_popover" }).catch(function () {});
        }
      }
    });

    $("moreRulesBtn").addEventListener("click", function () {
      openDashboardTab("auto_rules");
    });
    $("moreBleRoleSwitchBtn").addEventListener("click", function () {
      closeMoreMenu(false);
      var targetRole = this.getAttribute("data-target-role") || "backup";
      Client.post("/api/action", { action: "ble_set_session_role", role: targetRole })
        .then(function (r) {
          if (r && r.state) {
            state = r.state;
            render(state);
          } else {
            fetchState();
          }
        })
        .catch(function () {});
    });
    $("moreThemeBtn").addEventListener("click", function () {
      var cur = (state && (state.ui_theme || state.theme)) || "auto";
      var next = cur === "auto" ? "light" : (cur === "light" ? "dark" : "auto");
      saveConfig({ ui_theme: next });
    });
    $("moreLangBtn").addEventListener("click", function () {
      var next = lang === "en" ? "zh" : "en";
      saveConfig({ language: next });
    });
    $("moreLogBtn").addEventListener("click", function () {
      closeMoreMenu(false);
      Client.post("/api/action", { action: "open_log" }).catch(function () {});
    });
    $("moreQuitBtn").addEventListener("click", function () {
      Client.post("/api/action", { action: "quit_app" }).catch(function () {});
    });

    /* Card 1 — Auto-Lighting & Focus Quick Pills */
    $("popAutoPowerBtn").addEventListener("click", function () {
      if (!state) return;
      saveConfig({ auto_enabled: !state.auto_enabled });
    });
    $("popAutoAmbientBtn").addEventListener("click", function () {
      if (!state) return;
      saveConfig({ auto_brightness_enabled: !state.auto_brightness_enabled });
    });
    $("popAutoRhythmBtn").addEventListener("click", function () {
      if (!state) return;
      var cur = state.rhythm && state.rhythm.enabled != null ? !!state.rhythm.enabled : !!state.rhythm_enabled;
      saveConfig({ rhythm_enabled: !cur });
    });

    $("popFocusPillBtn").addEventListener("click", function () {
      if (!state) return;
      var focus = state.focus || {};
      var fPhase = focus.state || focus.phase || "idle";
      if (fPhase === "idle") {
        runAction({ action: "focus_start", minutes: getFocusTargetMinutes(state) });
      } else if (fPhase === "running") {
        runAction({ action: "focus_pause" });
      } else if (fPhase === "paused_manual" || fPhase === "waiting_resume" || fPhase === "paused_away") {
        runAction({ action: "focus_resume" });
      }
    });
    $("popFocusStopBtn").addEventListener("click", function () {
      runAction({ action: "focus_stop" });
    });
    $("popRestoreBtn").addEventListener("click", function () {
      runAction({ action: "restore_lamp_auto" });
    });
    $("popBreakSnoozeBtn").addEventListener("click", function () {
      runAction({ action: "break_snooze", minutes: 5 });
    });
    $("popBreakSkipBtn").addEventListener("click", function () {
      runAction({ action: "break_skip" });
    });

    /* Card 1 — Primary Light Power & Sliders */
    $("popPowerBtn").addEventListener("click", function () {
      if (!state || !hasPrimaryDevice(state)) return;
      if (state.device_online !== true && !canBlindControl(state)) return;
      var nextOn = effectivePower(state) !== true;
      Client.post("/api/power", { power_on: nextOn })
        .then(function (r) {
          if (r && r.state) { state = r.state; render(state); } else { fetchState(); }
        })
        .catch(function () { if (state) render(state); });
    });

    bindLiveSlider({
      id: "popBrightSlider",
      dragKey: "bright",
      debounceKey: "popB",
      endpoint: "/api/brightness",
      guard: function () {
        return !!(state && state.device_online === true && state.last_known_power === true);
      },
      onInput: function (v) {
        $("popBrightVal").textContent = v + "%";
      },
      payload: function (v) {
        return { brightness: v };
      },
    });

    bindLiveSlider({
      id: "popCtSlider",
      dragKey: "ct",
      debounceKey: "popCt",
      endpoint: "/api/color_temp",
      guard: function () {
        return !!(state && state.device_online === true && state.last_known_power === true);
      },
      onInput: function (v) {
        $("popCtVal").textContent = v + "K";
      },
      payload: function (v) {
        return { color_temp: v };
      },
    });

    /* Card 2 — 随身 (BLE Presence Quick Pills) */
    $("popBleUnlockBtn").addEventListener("click", function () {
      if (!state) return;
      var ble = state.ble || {};
      if (!ble.enabled) {
        saveConfig({ ble_enabled: true, ble_paused: false, ble_auto_unlock_enabled: true });
      } else {
        saveConfig({ ble_auto_unlock_enabled: !ble.auto_unlock_enabled });
      }
    });
    $("popBleLockBtn").addEventListener("click", function () {
      if (!state) return;
      var ble = state.ble || {};
      if (!ble.enabled) {
        saveConfig({ ble_enabled: true, ble_paused: false, ble_auto_lock_enabled: true });
      } else {
        saveConfig({ ble_auto_lock_enabled: !ble.auto_lock_enabled });
      }
    });
    $("popBlePauseBtn").addEventListener("click", function () {
      if (!state) return;
      var ble = state.ble || {};
      if (!ble.enabled) {
        saveConfig({ ble_enabled: true, ble_paused: false });
      } else if (ble.paused) {
        saveConfig({ ble_paused: false });
      } else {
        saveConfig({ ble_paused: true });
      }
    });
    $("popBleLockNowBtn").addEventListener("click", function () {
      runAction({ action: "ble_lock_now" });
    });

    /* Card 3 — Popover Auto-Update Bar */
    if ($("popUpdateBtn")) {
      $("popUpdateBtn").addEventListener("click", function () {
        var mode = $("popUpdateBtn").getAttribute("data-update-mode");
        if (mode === "install") {
          runAction({ action: "update_install" });
        } else {
          openDashboardTab("settings");
        }
      });
    }

    if (window.ResizeObserver && $("popRoot")) {
      new ResizeObserver(function () { reportHeight(false); }).observe($("popRoot"));
    }
  }

  window.__lbRefresh = requestRefresh;
  window.__lbReportHeight = function () { reportHeight(true); };
  window.__lbShowView = function (v) {
    if (v === "more") openMoreMenu();
    else closeMoreMenu(false);
  };

  bindEvents();
  fetchState();
  setInterval(function () {
    if (!document.hidden && !Client.isBusy() && !isAnyDragging()) fetchState();
  }, 2200);
  setInterval(function () {
    var uSt = state && state.update && state.update.state;
    if (
      (uSt === "checking" || uSt === "downloading" || uSt === "verifying") &&
      !document.hidden &&
      !Client.isBusy() &&
      !isAnyDragging()
    ) {
      fetchState();
    }
  }, 1000);
})();
