/* Lumi v1.4.1 Menu Bar Popover Controller — Honest Tri-State & Multi-Group Renderer */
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
  var focusMin = 25;
  var userPickedFocusMin = false;
  var focusPickSeq = 0;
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

  function formatCacheAge(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    if (s < 60) return t("wireless_age_now");
    if (s < 3600) return t("wireless_age_min", { n: Math.floor(s / 60) });
    if (s < 86400) return t("wireless_age_hour", { n: Math.floor(s / 3600) });
    return t("wireless_age_day", { n: Math.floor(s / 86400) });
  }

  function handleRetry() {
    if (retryingLamp) return;
    retryingLamp = true;
    if (state) render(state);
    Client.post("/api/action", { action: "lan_scan" })
      .then(function (r) {
        if (r && r.state) state = r.state;
        if (!r) return;
        /* 重试结果必须给出明确反馈，否则用户只能看到横幅原样不动 */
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
    Client.post("/api/action", { action: "open_dashboard", tab: tab || "lighting" }).catch(function () {});
  }

  function getLightGroups(s) {
    if (Array.isArray(s.light_groups) && s.light_groups.length > 0) {
      return s.light_groups;
    }
    var legacy = Array.isArray(s.group_devices)
      ? s.group_devices.filter(function (g) { return g.enabled !== false; })
      : [];
    if (legacy.length > 0) {
      return [{
        id: "grp_default",
        name: t("group_title"),
        sync_with_primary: !!s.group_sync_enabled,
        include_primary: true,
        members: legacy,
        total_count: legacy.length + (hasPrimaryDevice(s) ? 1 : 0),
      }];
    }
    return [];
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
    var ble = s.ble || {};
    var focus = s.focus || {};
    var brk = s.break_reminder || s.eye_break || {};
    var signedIn = !!(s.has_credentials || s.mijia_signed_in);
    var curLux = getAmbientLux(s);

    var defMin = Number(focus.default_minutes || s.focus_default_minutes || 0);
    if (!userPickedFocusMin && defMin > 0 && defMin <= 240) {
      focusMin = Math.round(defMin);
    }
    /* 默认时长不在 25/45 时，补一个自定义时长按钮，保证总有一个按钮处于选中态 */
    var customChip = $("popFocusCustomChip");
    if (customChip) {
      var isPreset = focusMin === 25 || focusMin === 45;
      customChip.hidden = isPreset;
      if (!isPreset) {
        customChip.setAttribute("data-fmin", String(focusMin));
        customChip.textContent = focusMin + "m";
      }
    }

    /* 1. Header Lux & More Menu Dynamic Items */
    $("popLuxVal").textContent = curLux != null ? Math.round(curLux) + " lx" : "—";

    var blePauseBtn = $("moreBlePauseBtn");
    if (ble.enabled) {
      blePauseBtn.hidden = false;
      blePauseBtn.textContent = ble.paused ? t("pop_more_resume_ble") : t("pop_more_pause_ble");
    } else {
      blePauseBtn.hidden = true;
    }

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

    /* 2. Independent Auto-Lighting Quick Pills */
    var pPower = $("popAutoPowerBtn");
    var pAmb = $("popAutoAmbientBtn");
    var pRhy = $("popAutoRhythmBtn");
    pPower.classList.toggle("active", !!s.auto_enabled);
    pPower.setAttribute("aria-pressed", String(!!s.auto_enabled));
    pAmb.classList.toggle("active", !!s.auto_brightness_enabled);
    pAmb.setAttribute("aria-pressed", String(!!s.auto_brightness_enabled));
    pRhy.classList.toggle("active", !!rhythm.enabled);
    pRhy.setAttribute("aria-pressed", String(!!rhythm.enabled));

    /* 3. Contextual Banner (Strict Honest Connection State) */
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
      /* 离开灯具局域网时后端同时会把 device_online 置为 false，需优先于“离线”分支提示 */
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

    /* 4. Primary Light Card */
    var lampDisplayName = hasPrimary
      ? (s.model_label || s.device_name || (s.primary_device && (s.primary_device.name || s.primary_device.model_label)) || t("primary_card_default"))
      : t("no_device");
    $("popLampName").textContent = lampDisplayName;

    var popCard = $("popLampCard");
    var pwrBtn = $("popPowerBtn");
    var blind = canBlindControl(s);
    var shownOn = poweredOn || (blind && effectivePower(s) === true);
    if (popCard) popCard.classList.toggle("is-lit", !!(online && shownOn));
    pwrBtn.disabled = !(online || blind);
    pwrBtn.classList.toggle("is-on", shownOn);
    pwrBtn.classList.toggle("is-unconfirmed", blind);
    pwrBtn.setAttribute("aria-pressed", String(shownOn));
    $("popPowerLabel").textContent = shownOn ? t("power_toggle_on") : t("power_toggle_off");

    var supportsDim = !hasPrimary || s.supports_brightness !== false;
    var supportsCt = !hasPrimary || s.supports_color_temp !== false;
    /* 未绑定主灯时不展示调光区，避免出现“上次 54%”之类与任何灯具无关的陈旧读数 */
    $("popSlidersWrap").hidden = !hasPrimary || !!(!supportsDim && !supportsCt);
    $("popSlidersWrap").classList.toggle("is-muted", !canTune);

    var bBlock = $("popBrightBlock");
    bBlock.hidden = !supportsDim;
    $("popBrightSlider").disabled = !canTune;
    var rawB = s.last_known_brightness;
    var hasKnownB = rawB != null && Number.isFinite(Number(rawB));
    bBlock.classList.toggle("is-unknown", !hasKnownB);
    if (!dragging.bright) {
      if (hasKnownB) {
        $("popBrightSlider").value = String(rawB);
        $("popBrightVal").textContent = online
          ? Math.round(Number(rawB)) + "%"
          : t("last_reading", { val: Math.round(Number(rawB)) + "%" });
      } else {
        $("popBrightVal").textContent = "—";
      }
    }

    var ctMin = Number(s.color_temp_min || 2700);
    var ctMax = Number(s.color_temp_max || 6500);
    var ctBlock = $("popCtBlock");
    ctBlock.hidden = !supportsCt;
    $("popCtSlider").min = String(ctMin);
    $("popCtSlider").max = String(ctMax);
    $("popCtSlider").disabled = !canTune;
    $("popCtMin").textContent = t("warm_k", { k: ctMin });
    $("popCtMax").textContent = t("cool_k", { k: ctMax });

    var rawCt = s.last_known_color_temp;
    var hasKnownCt = rawCt != null && Number.isFinite(Number(rawCt));
    ctBlock.classList.toggle("is-unknown", !hasKnownCt);
    if (!dragging.ct) {
      if (hasKnownCt) {
        $("popCtSlider").value = String(rawCt);
        $("popCtVal").textContent = online
          ? Math.round(Number(rawCt)) + " K"
          : t("last_reading", { val: Math.round(Number(rawCt)) + " K" });
      } else {
        $("popCtVal").textContent = "—";
      }
    }

    var activeScene = (canTune && s.manual_brightness_override) ? s.active_scene : null;
    ["daily", "work", "rest"].forEach(function (sc) {
      var sb = sc === "daily" ? $("popSceneDaily") : (sc === "work" ? $("popSceneWork") : $("popSceneRest"));
      sb.disabled = !canTune;
      sb.classList.toggle("active", activeScene === sc);
    });

    /* Lamp Note, State Sync & Restore Auto */
    var noteEl = $("popLampNote");
    var restBtn = $("popRestoreBtn");
    var syncBtn = $("popSyncStateBtn");
    var anyAuto = !!(s.auto_brightness_enabled || rhythm.enabled);
    var inGrace = !!(rhythm.manual_grace || rhythm.manual_grace_active);
    var graceSec = Number(rhythm.grace_remaining_seconds || 0);
    var hasGrace = !!(rhythm.enabled && inGrace && graceSec > 0);
    syncBtn.hidden = true;

    if (!hasPrimary) {
      noteEl.textContent = t("setup_needed_desc_short");
      restBtn.hidden = true;
    } else if (checking) {
      noteEl.textContent = t("lamp_checking");
      restBtn.hidden = true;
    } else if (!online) {
      /* 顶部横幅已说明离线原因，这里只解释下方读数的含义，避免两处重复同一句话 */
      if (s.lan_rpc_unresponsive) {
        var ep = effectivePower(s);
        noteEl.textContent = ep === null
          ? t("lamp_rpc_note")
          : t("lamp_unconfirmed_note", { state: t(ep ? "word_lit" : "word_unlit") });
      } else {
        noteEl.textContent = t("unreachable_desc");
      }
      restBtn.hidden = true;
    } else if (stateUnknown) {
      noteEl.textContent = t("lamp_state_unknown_sync");
      syncBtn.hidden = false;
      restBtn.hidden = true;
    } else if (poweredOff) {
      var alsTh = s.bright_lux_threshold != null ? Number(s.bright_lux_threshold) : 100;
      if (s.auto_enabled && s.als_gate_enabled && curLux != null && curLux >= alsTh) {
        noteEl.textContent = t("lamp_off_als_gated", { lux: Math.round(alsTh) });
      } else {
        noteEl.textContent = t("lamp_off_hint");
      }
      restBtn.hidden = true;
    } else if (s.manual_brightness_override) {
      noteEl.textContent = (s.active_scene === "daily" || s.active_scene === "work" || s.active_scene === "rest")
        ? t("lamp_manual_scene", { scene: t("scene_" + s.active_scene) })
        : t("lamp_manual_custom");
      restBtn.hidden = !anyAuto;
    } else if (hasGrace) {
      noteEl.textContent = t("lamp_rhythm_grace_left", { min: Math.max(1, Math.ceil(graceSec / 60)) });
      restBtn.hidden = false;
    } else if (s.auto_brightness_enabled && rhythm.enabled) {
      noteEl.textContent = t("lamp_auto_following");
      restBtn.hidden = true;
    } else if (s.auto_brightness_enabled) {
      noteEl.textContent = t("lamp_auto_ambient_only");
      restBtn.hidden = true;
    } else if (rhythm.enabled) {
      noteEl.textContent = t("lamp_auto_rhythm_only", { ct: rhythm.target_ct || 4600 });
      restBtn.hidden = true;
    } else {
      noteEl.textContent = t("lamp_auto_off");
      restBtn.hidden = true;
    }

    /* Multi-Group Quick Rows */
    var groups = getLightGroups(s);
    var grpBar = $("popGroupBar");
    grpBar.innerHTML = "";
    grpBar.hidden = groups.length === 0;
    groups.forEach(function (g) {
      var row = document.createElement("div");
      row.className = "pop-group-row";
      var meta = document.createElement("div");
      meta.className = "pop-group-meta";
      var lbl = document.createElement("span");
      lbl.className = "pop-group-label";
      var nCount = Number(g.total_count != null ? g.total_count : ((g.members || []).length));
      lbl.textContent = (g.name || t("group_title")) + " · " + t("group_count_lamps", { n: nCount });
      meta.appendChild(lbl);
      if (g.sync_with_primary) {
        var syncTag = document.createElement("span");
        syncTag.className = "pop-group-sync-chip";
        syncTag.textContent = t("group_sync_chip");
        syncTag.title = t("group_sync_badge");
        meta.appendChild(syncTag);
      }
      var btns = document.createElement("div");
      btns.className = "pop-group-btns";
      function triggerGroupPower(groupObj, powerOn) {
        Client.post("/api/group_power", { power_on: powerOn, group_id: groupObj.id })
          .then(function (res) {
            if (!res) return;
            if (res.ok) {
              if (!res.warning) {
                showToast(
                  t(powerOn ? "group_on_toast" : "group_off_toast", {
                    name: groupObj.name || t("group_title"),
                  })
                );
              }
            } else if (res.error) {
              showToast(res.error, true);
            }
          })
          .catch(function () {})
          .finally(fetchState);
      }
      var onB = document.createElement("button");
      onB.type = "button";
      onB.className = "pop-mini-btn";
      onB.textContent = t("group_all_on");
      onB.addEventListener("click", function () { triggerGroupPower(g, true); });
      var offB = document.createElement("button");
      offB.type = "button";
      offB.className = "pop-mini-btn";
      offB.textContent = t("group_all_off");
      offB.addEventListener("click", function () { triggerGroupPower(g, false); });
      btns.appendChild(onB);
      btns.appendChild(offB);
      row.appendChild(meta);
      row.appendChild(btns);
      grpBar.appendChild(row);
    });

    /* 4b. Native Wireless Audio & Peripheral Battery Card */
    var wireless = s.wireless || {};
    var wListRaw = Array.isArray(wireless.popover_devices) && wireless.popover_devices.length > 0
      ? wireless.popover_devices
      : (Array.isArray(wireless.devices)
        ? wireless.devices.filter(function (d) { return d && d.state && d.state !== "disconnected"; })
        : []);
    var wCard = $("popWirelessCard");
    var wListEl = $("popWirelessList");
    var lowThresh = Number(s.wireless_low_battery_threshold || 20);
    if (wCard && wListEl) {
      wListEl.innerHTML = "";
      wCard.hidden = wListRaw.length === 0;
      wListRaw.forEach(function (d) {
        var row = document.createElement("div");
        row.className = "pop-w-row";

        var main = document.createElement("div");
        main.className = "pop-w-main";

        var nm = document.createElement("div");
        nm.className = "pop-w-name";
        nm.textContent = d.name || t("wireless_unnamed_device");
        main.appendChild(nm);

        var badges = document.createElement("div");
        badges.className = "pop-w-badges";

        if (d.is_default_output) {
          var outTag = document.createElement("span");
          outTag.className = "pop-w-pill is-active-out";
          outTag.textContent = t("wireless_state_active_output");
          badges.appendChild(outTag);
        }

        var hasPods = d.left_battery != null || d.right_battery != null || d.case_battery != null;
        if (hasPods) {
          [
            ["wireless_pod_l", d.left_battery, d.left_charging, false],
            ["wireless_pod_r", d.right_battery, d.right_charging, false],
            ["wireless_pod_case", d.case_battery, d.case_charging, !!d.case_cached],
          ].forEach(function (entry) {
            if (entry[1] == null) return;
            var pct = Math.round(Number(entry[1]));
            var pill = document.createElement("span");
            pill.className = "pop-w-pill" +
              (!entry[2] && !entry[3] && pct <= lowThresh ? " is-low" : "") +
              (entry[3] ? " is-muted" : "");
            pill.textContent = t(entry[0]) + " " + pct + "%" + (entry[2] ? " ⚡" : "");
            badges.appendChild(pill);
          });
        } else if (d.battery != null || d.cached_battery != null) {
          var rawBatt = d.battery != null ? d.battery : d.cached_battery;
          var bPct = Math.round(Number(rawBatt));
          var isCachedBatt = d.battery == null || !!d.battery_cached;
          var trKey = "wireless_tag_" + (d.transport === "2.4g" || d.transport === "24g" ? "24g" : (d.transport || "bt"));
          if (d.state === "asleep_cached") {
            var stAgePill = document.createElement("span");
            stAgePill.className = "pop-w-pill is-muted";
            stAgePill.textContent = t(trKey) + " · " + t("wireless_state_asleep_cached", { age: formatCacheAge(d.age_seconds) });
            badges.appendChild(stAgePill);
            var cBattPill = document.createElement("span");
            cBattPill.className = "pop-w-pill is-muted";
            cBattPill.textContent = bPct + "%" + (d.charging ? " ⚡" : "");
            badges.appendChild(cBattPill);
          } else {
            var bPill = document.createElement("span");
            bPill.className = "pop-w-pill" +
              (!d.charging && !isCachedBatt && bPct <= lowThresh ? " is-low" : "") +
              (isCachedBatt ? " is-muted" : "");
            bPill.textContent = t(trKey) + " · " + bPct + "%" + (d.charging ? " ⚡" : "");
            badges.appendChild(bPill);
          }
        } else if (d.state === "unsupported_24g") {
          var uPill = document.createElement("span");
          uPill.className = "pop-w-pill is-muted";
          uPill.textContent = t("wireless_tag_24g") + " · " + t("wireless_pop_readonly");
          badges.appendChild(uPill);
        } else {
          var wTrKey = "wireless_tag_" + (d.transport === "2.4g" || d.transport === "24g" ? "24g" : (d.transport || "bt"));
          var wPill = document.createElement("span");
          wPill.className = "pop-w-pill is-muted";
          var wStateText = d.state === "asleep_cached"
            ? t("wireless_state_asleep_cached", { age: formatCacheAge(d.age_seconds) })
            : t(d.state === "asleep"
              ? "wireless_state_asleep"
              : (d.state === "nearby" ? "wireless_state_nearby" : "wireless_state_connected"));
          wPill.textContent = t(wTrKey) + " · " + wStateText;
          badges.appendChild(wPill);
        }

        main.appendChild(badges);
        row.appendChild(main);

        if (d.audio_routable && d.id) {
          var actBtn = document.createElement("button");
          actBtn.type = "button";
          actBtn.className = "pop-mini-btn";
          var actKind = d.is_default_output ? "disconnect" : (d.audio_connected ? "set_output" : "connect");
          actBtn.textContent = d.is_default_output
            ? t("wireless_btn_disconnect")
            : (d.audio_connected ? t("wireless_btn_set_output") : t("wireless_btn_connect"));
          actBtn.addEventListener("click", function () {
            runAction({
              action: "wireless_audio_action",
              device_id: d.id,
              audio_action: actKind,
            }).then(function (res) {
              if (res && res.ok !== false) {
                showToast(
                  t(
                    actKind === "disconnect"
                      ? "wireless_audio_disconnected_toast"
                      : "wireless_audio_switched_toast",
                    { name: d.name || "" }
                  )
                );
              }
            });
          });
          row.appendChild(actBtn);
        }

        wListEl.appendChild(row);
      });
    }

    /* 5. Focus Timer & Active Eye-Break Strip */
    var fPhase = focus.state || focus.phase || "idle";
    var fClock = $("popFocusClock");
    var fSub = $("popFocusSub");
    $("popFocusDurChips").hidden = fPhase !== "idle";
    $("popFocusStartBtn").hidden = fPhase !== "idle";
    $("popFocusPauseBtn").hidden = fPhase !== "running";
    $("popFocusResumeBtn").hidden = !(fPhase === "paused_manual" || fPhase === "waiting_resume" || fPhase === "paused_away");
    $("popFocusStopBtn").hidden = fPhase === "idle";

    document.querySelectorAll("#popFocusDurChips [data-fmin]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-fmin")) === focusMin);
    });

    if (fPhase === "idle") {
      fClock.hidden = true;
      fSub.textContent = s.focus_light_enabled
        ? t("pop_focus_idle_with_ct", { min: focusMin, ct: s.focus_target_ct || 5000 })
        : t("pop_focus_idle_no_ct", { min: focusMin });
    } else {
      fClock.hidden = false;
      var rem = fPhase === "resting" ? focus.rest_remaining_seconds : focus.remaining_seconds;
      fClock.textContent = formatClock(rem);
      var roundNum = Number(focus.cycle_round || 0);
      var autoCycle = focus.auto_cycle != null ? !!focus.auto_cycle : s.focus_auto_cycle !== false;
      var fMap = {
        running: "focus_state_running",
        paused_away: "focus_state_paused_away",
        paused_manual: "focus_state_paused_manual",
        waiting_resume: "focus_state_waiting_resume",
        resting: "focus_state_resting",
      };
      if (fPhase === "running" && autoCycle && roundNum >= 1) {
        fSub.textContent = t("focus_state_running_round", { n: roundNum });
      } else if (fPhase === "resting" && autoCycle && roundNum >= 1) {
        fSub.textContent = t("pop_focus_resting_cycle", { next: roundNum + 1 });
      } else {
        fSub.textContent = t(fMap[fPhase] || "focus_state_running");
      }
    }

    var brkResting = !!(brk.enabled && brk.phase === "resting");
    $("popBreakStrip").hidden = !brkResting;
    if (brkResting) {
      $("popBreakText").textContent = t("pop_break_resting", {
        sec: Math.ceil(Number(brk.rest_remaining_seconds || 0)),
      });
    }

    setTimeout(function () { reportHeight(false); }, 0);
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

    /* Console Entry: sticky footer + "⋯" menu (always reachable) */
    $("moreDashBtn").addEventListener("click", function () {
      openDashboardTab("lighting");
    });
    $("footDashBtn").addEventListener("click", function () {
      openDashboardTab("lighting");
    });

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
    $("moreBlePauseBtn").addEventListener("click", function () {
      closeMoreMenu(false);
      var curPaused = !!(state && state.ble && state.ble.paused);
      saveConfig({ ble_paused: !curPaused });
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

    /* 3 Independent Auto-Lighting Pills */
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
      var cur = !!(state.rhythm && state.rhythm.enabled);
      saveConfig({ rhythm_enabled: !cur });
    });

    /* Primary Light Controls */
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
        $("popCtVal").textContent = v + " K";
      },
      payload: function (v) {
        return { color_temp: v };
      },
    });

    document.querySelectorAll(".pop-scene-btn[data-scene]").forEach(function (b) {
      b.addEventListener("click", function () {
        if (!state || state.device_online !== true || state.last_known_power !== true) return;
        runAction({ action: "apply_scene", scene: b.getAttribute("data-scene") });
      });
    });

    $("popSyncStateBtn").addEventListener("click", function () {
      runAction({ action: "sync_state" });
    });
    $("popRestoreBtn").addEventListener("click", function () {
      runAction({ action: "restore_lamp_auto" });
    });
    $("popWirelessRefreshBtn").addEventListener("click", function () {
      runAction({ action: "wireless_refresh" }).then(function (res) {
        if (res) showToast(t("wireless_refreshed_toast"));
      });
    });
    $("popWirelessMoreBtn").addEventListener("click", function () {
      openDashboardTab("wireless");
    });

    /* Focus & Break */
    document.querySelectorAll("#popFocusDurChips [data-fmin]").forEach(function (b) {
      b.addEventListener("click", function () {
        var seq = ++focusPickSeq;
        userPickedFocusMin = true;
        focusMin = Number(b.getAttribute("data-fmin"));
        if (state) render(state);
        saveConfig({ focus_default_minutes: focusMin }).finally(function () {
          if (seq === focusPickSeq) {
            userPickedFocusMin = false;
            if (state) render(state);
          }
        });
      });
    });
    $("popFocusStartBtn").addEventListener("click", function () {
      runAction({ action: "focus_start", minutes: focusMin });
    });
    $("popFocusPauseBtn").addEventListener("click", function () {
      runAction({ action: "focus_pause" });
    });
    $("popFocusResumeBtn").addEventListener("click", function () {
      runAction({ action: "focus_resume" });
    });
    $("popFocusStopBtn").addEventListener("click", function () {
      runAction({ action: "focus_stop" });
    });
    $("popBreakSnoozeBtn").addEventListener("click", function () {
      runAction({ action: "break_snooze", minutes: 5 });
    });
    $("popBreakSkipBtn").addEventListener("click", function () {
      runAction({ action: "break_skip" });
    });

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
})();
