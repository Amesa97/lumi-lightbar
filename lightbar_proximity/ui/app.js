/* Lumi v1.4.1 Dashboard Application — Single-Source State Renderer */
(function () {
  "use strict";

  var I18n = window.LumiI18n;
  var Client = window.LumiClient;
  var state = null;
  var lang = "zh";
  var activeTab = "lighting";
  var bleScanning = false;
  var SLOT_BLE_UI = {
    primary: {
      slot: "primary",
      dropdownId: "bleDeviceDropdown",
      btnId: "bleDeviceDropdownBtn",
      menuId: "bleDeviceDropdownMenu",
      labelId: "bleDeviceDropdownLabel",
      selectId: "bleDeviceSelect",
      placeholderKey: "ble_device_select_placeholder",
      unbindKey: "ble_dropdown_unbind",
      boundToastKey: "ble_device_bound_toast",
      unboundToastKey: "ble_device_unbound_toast",
    },
    backup: {
      slot: "backup",
      dropdownId: "bleBackupDeviceDropdown",
      btnId: "bleBackupDeviceDropdownBtn",
      menuId: "bleBackupDeviceDropdownMenu",
      labelId: "bleBackupDeviceDropdownLabel",
      selectId: "bleBackupDeviceSelect",
      placeholderKey: "ble_backup_device_placeholder",
      unbindKey: "ble_backup_dropdown_unbind",
      boundToastKey: "ble_backup_device_bound_toast",
      unboundToastKey: "ble_backup_device_unbound_toast",
    },
  };
  var bleMenuOpenState = { primary: false, backup: false };
  var lastBleMenuSigMap = { primary: "", backup: "" };
  var retryingLamp = false;
  var selectedFocusMin = 25;
  var userPickedFocusMin = false;
  var focusPickSeq = 0;
  var pendingFocusCommitMin = null;
  var focusStarting = false;
  var groupDraft = null;
  var savingGroup = false;
  var lastComposerCatalogKey = "";
  var toastTimer = null;
  var dragging = {};
  var dragSeq = {};
  var debounceTimers = {};
  var deferredRefresh = false;

  function $(id) {
    return document.getElementById(id);
  }

  function t(key, vars) {
    return I18n.t(lang, key, vars);
  }

  function showToast(msg, isError, durationMs) {
    var el = $("toast");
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

  function formatLanProbeFeedback(res) {
    if (res.online) return { msg: t("retry_ok_toast"), isError: false };
    if (res.found || res.lan_rpc_unresponsive) {
      var u = formatUptime(res.lan_uptime_seconds);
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

  function applyTheme(s) {
    document.documentElement.setAttribute("data-theme", resolveTheme(s));
  }

  if (window.matchMedia) {
    var mq = window.matchMedia("(prefers-color-scheme: dark)");
    if (mq && typeof mq.addEventListener === "function") {
      mq.addEventListener("change", function () {
        if (state) applyTheme(state);
      });
    }
  }

  function hasPrimaryDevice(s) {
    return !!(s && (s.did || s.primary_device));
  }

  function getPrimaryDisplayName(s) {
    if (!hasPrimaryDevice(s)) return t("no_device");
    return (
      s.model_label ||
      s.device_name ||
      (s.primary_device && (s.primary_device.name || s.primary_device.model_label)) ||
      t("primary_card_default")
    );
  }

  function formatDeviceLabel(dev) {
    var base = (dev && (dev.name || dev.model_label || dev.model || dev.did)) || t("fallback_light");
    if (dev && dev.room) {
      return dev.room + " · " + base;
    }
    return base;
  }

  function serviceKeyOf(dev) {
    return String(dev.did || "") + ":" + Number(dev.siid || 2) + ":" + Number(dev.piid || 1);
  }

  function getEffectiveGroups(s) {
    if (!s) return [];
    if (Array.isArray(s.light_groups) && s.light_groups.length > 0) {
      return s.light_groups;
    }
    var legacy = Array.isArray(s.group_devices)
      ? s.group_devices.filter(function (g) { return g && g.enabled !== false; })
      : [];
    if (legacy.length > 0) {
      return [
        {
          id: "grp_default",
          name: t("group_title"),
          sync_with_primary: !!s.group_sync_enabled,
          include_primary: true,
          members: legacy,
          total_count: legacy.length + (hasPrimaryDevice(s) ? 1 : 0),
        },
      ];
    }
    return [];
  }

  function countGroupLamps(grp, s) {
    if (!grp) return 0;
    if (grp.total_count != null && Number.isFinite(Number(grp.total_count))) {
      return Number(grp.total_count);
    }
    var n = grp.include_primary && hasPrimaryDevice(s) ? 1 : 0;
    var members = Array.isArray(grp.members) ? grp.members : [];
    members.forEach(function (m) {
      if (m && m.enabled !== false) n += 1;
    });
    return n;
  }

  /* 灯具回应心跳但不回执指令时，最后一次发出的开/关只能算“未确认” */
  function effectivePower(s) {
    if (s.last_known_power === true || s.last_known_power === false) return s.last_known_power;
    var u = s.unconfirmed_power;
    return u && typeof u.power === "boolean" ? u.power : null;
  }

  function canBlindControl(s) {
    return hasPrimaryDevice(s) && s.device_online !== true && !!s.lan_rpc_unresponsive;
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

  /* 外接屏调光使用传感器原始照度（含挂灯补光），与后端保持一致；缺失时回退到环境光估算值 */
  function getRawLux(s) {
    if (s && s.raw_lux != null && Number.isFinite(Number(s.raw_lux))) {
      return Number(s.raw_lux);
    }
    return getAmbientLux(s);
  }

  function applyStaticI18n() {
    document.documentElement.lang = lang === "en" ? "en" : "zh-CN";
    document.querySelectorAll("[data-i18n]").forEach(function (el) {
      var key = el.getAttribute("data-i18n");
      if (key) el.textContent = t(key);
    });
    document.querySelectorAll("[data-i18n-title]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-title");
      if (key) el.setAttribute("title", t(key));
    });
    document.querySelectorAll("[data-i18n-placeholder]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-placeholder");
      if (key) el.setAttribute("placeholder", t(key));
    });
    document.querySelectorAll("[data-i18n-aria]").forEach(function (el) {
      var key = el.getAttribute("data-i18n-aria");
      if (key) el.setAttribute("aria-label", t(key));
    });
    document.querySelectorAll("[data-dur-sec]").forEach(function (el) {
      el.textContent = formatDurationLabel(Number(el.getAttribute("data-dur-sec")));
    });
  }

  /* v2.0 时长统一写法：中文「30 秒 / 2 分钟」，英文「30s / 2 min」 */
  function formatDurationLabel(sec) {
    var n = Math.max(0, Math.round(Number(sec) || 0));
    var en = lang === "en";
    if (n >= 60 && n % 60 === 0) {
      var m = n / 60;
      return en ? m + " min" : m + " 分钟";
    }
    return en ? n + "s" : n + " 秒";
  }

  /* v2.0：原「参数与规则细调」抽屉已并入「灯具与屏幕」页 */
  function openAutoDrawer() {
    activateTab("devices", { scrollId: "autoRulesSection" });
  }

  document.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape" && (bleMenuOpenState.primary || bleMenuOpenState.backup)) {
      closeAllBleDropdowns();
    }
  });

  /* ==================== Tab Navigation & Deep Linking ==================== */

  function syncBleScanForTab(nextTab) {
    var splashEl = $("moduleSplash");
    var splashOpen = !!(splashEl && !splashEl.hidden);
    var shouldScan = nextTab === "proximity" && !document.hidden && !splashOpen;
    if (shouldScan && !bleScanning) {
      bleScanning = true;
      Client.post("/api/action", { action: "ble_scan_start" }).catch(function () {});
    } else if (!shouldScan && bleScanning) {
      bleScanning = false;
      Client.post("/api/action", { action: "ble_scan_stop" }).catch(function () {});
    }
  }

  function scrollToSection(sectionId) {
    var target = $(sectionId);
    if (!target) return;
    setTimeout(function () {
      target.scrollIntoView({ behavior: "smooth", block: "start" });
    }, 40);
  }

  function activateTab(rawTab, opts) {
    opts = opts || {};
    var nextTab = rawTab || "lighting";
    var scrollId = opts.scrollId || null;
    var openComposerAfter = false;

    if (nextTab === "desk" || nextTab === "home") {
      nextTab = "lighting";
    } else if (nextTab === "focus") {
      nextTab = "rhythm";
    } else if (nextTab === "sensing") {
      nextTab = "proximity";
    } else if (nextTab === "proximity_adv" || nextTab === "ble_advanced") {
      nextTab = "proximityAdv";
    } else if (nextTab === "guard" || nextTab === "auto_rules") {
      nextTab = "devices";
      scrollId = "autoRulesSection";
    } else if (nextTab === "devices_composer") {
      nextTab = "devices";
      scrollId = "lightGroupsSection";
      openComposerAfter = true;
    } else if (nextTab === "display") {
      nextTab = "devices";
      scrollId = "displaySection";
    }

    var validTabs = ["lighting", "rhythm", "proximity", "proximityAdv", "devices", "settings"];
    if (validTabs.indexOf(nextTab) < 0) nextTab = "lighting";
    activeTab = nextTab;
    applyModuleForTab(nextTab);
    hideSplash();

    closeAllBleDropdowns();

    document.querySelectorAll(".nav-btn[data-tab]").forEach(function (btn) {
      var isAct = btn.getAttribute("data-tab") === nextTab;
      btn.classList.toggle("active", isAct);
      btn.setAttribute("aria-selected", String(isAct));
    });

    validTabs.forEach(function (tName) {
      var panel = $("tab-" + tName);
      if (panel) panel.classList.toggle("active", tName === nextTab);
    });

    syncBleScanForTab(nextTab);
    if (openComposerAfter) {
      openGroupComposer(null);
    } else if (scrollId) {
      scrollToSection(scrollId);
    }
    if (state) {
      if (nextTab === "rhythm") renderRhythmCurve(state);
      if (nextTab === "devices") {
        renderDisplayCurve(state);
        renderLampCurve(state);
      }
    }
  }

  /* ==================== v1.8 双板块：光感 / 随身 ==================== */

  var TAB_MODULE = {
    lighting: "glow",
    rhythm: "glow",
    devices: "glow",
    proximity: "guard",
    proximityAdv: "guard",
    settings: "settings",
  };
  var lastModuleTab = { glow: "lighting", guard: "proximity" };
  var navModule = "glow";
  var splashBusy = false;
  var floodTimer = null;

  function prefersReducedMotion() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function applyModuleForTab(tab) {
    var mod = TAB_MODULE[tab] || "glow";
    var win = $("appWindow");
    if (win) win.setAttribute("data-module", mod);
    if (mod !== "settings") {
      lastModuleTab[mod] = tab;
      navModule = mod;
    }
    /* 设置页不显示任何板块的子菜单，只能通过「光感 / 随身」带过渡进入 */
    document.querySelectorAll(".nav-btn[data-module]").forEach(function (btn) {
      btn.hidden = mod === "settings" || btn.getAttribute("data-module") !== navModule;
    });
    document.querySelectorAll(".module-seg-btn").forEach(function (btn) {
      var on = mod !== "settings" && btn.getAttribute("data-module") === mod;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-selected", String(on));
    });
  }

  function switchModule(mod, originEl) {
    var win = $("appWindow");
    var target = lastModuleTab[mod] || (mod === "guard" ? "proximity" : "lighting");
    if (win && win.getAttribute("data-module") === mod) return;
    floodTo(target, mod, originEl);
  }

  /* 从点击位置铺开目标颜色，再切到目标页；colorKey 对应 CSS 变量 --glow / --guard / --set */
  function floodTo(target, colorKey, originEl, afterFn) {
    var win = $("appWindow");
    var flood = $("moduleFlood");
    if (!flood || !win || prefersReducedMotion()) {
      splashBusy = false;
      activateTab(target);
      if (afterFn) afterFn();
      return;
    }
    var wr = win.getBoundingClientRect();
    var r = originEl ? originEl.getBoundingClientRect() : wr;
    flood.className = "module-flood";
    if (typeof flood.style.setProperty === "function") {
      flood.style.setProperty("--fx", Math.round(r.left + r.width / 2 - wr.left) + "px");
      flood.style.setProperty("--fy", Math.round(r.top + r.height / 2 - wr.top) + "px");
    }
    flood.style.background = "linear-gradient(135deg, var(--" + colorKey + "-1), var(--" + colorKey + "-2))";
    void flood.offsetWidth;
    flood.classList.add("go");
    clearTimeout(floodTimer);
    floodTimer = setTimeout(function () {
      splashBusy = false;
      clearTimeout(splashReturnTimer);
      activateTab(target);
      if (afterFn) afterFn();
      flood.classList.add("fade");
      floodTimer = setTimeout(function () {
        flood.className = "module-flood";
      }, 320);
    }, 560);
  }

  var splashReturnTimer = null;

  function showSplash(animate) {
    var sp = $("moduleSplash");
    if (!sp || (splashBusy && !sp.hidden)) return;
    closeAllBleDropdowns();
    clearTimeout(splashReturnTimer);
    if (state) renderSplash(state);
    if (animate && sp.hidden && !prefersReducedMotion()) {
      /* 左右两半从窗口两侧同时滑入，在中间合拢，再淡入文字 */
      splashBusy = true;
      sp.className = "module-splash returning pre";
      sp.hidden = false;
      void sp.offsetWidth;
      sp.classList.remove("pre");
      splashReturnTimer = setTimeout(function () {
        sp.classList.remove("returning");
        splashBusy = false;
        syncBleScanForTab(activeTab);
      }, 780);
      syncBleScanForTab(activeTab);
      return;
    }
    splashBusy = false;
    sp.className = "module-splash";
    sp.hidden = false;
    syncBleScanForTab(activeTab);
  }

  function hideSplash() {
    var sp = $("moduleSplash");
    if (!sp || splashBusy || sp.hidden) return;
    sp.hidden = true;
    sp.className = "module-splash";
  }

  function enterFromSplash(target) {
    var sp = $("moduleSplash");
    if (!sp || sp.hidden || splashBusy) return;
    var mod = TAB_MODULE[target] || "glow";
    if (prefersReducedMotion() || target === "settings") {
      activateTab(target);
      return;
    }
    splashBusy = true;
    sp.classList.add("chosen", "pick-" + mod);
    setTimeout(function () {
      activateTab(target);
      sp.classList.add("leaving");
      setTimeout(function () {
        splashBusy = false;
        sp.hidden = true;
        sp.className = "module-splash";
        syncBleScanForTab(activeTab);
      }, 360);
    }, 650);
  }

  function openVersionSettings(ev) {
    if (ev) {
      ev.preventDefault();
      ev.stopPropagation();
    }
    var win = $("appWindow");
    var sp = $("moduleSplash");
    var onSplash = !!(sp && !sp.hidden);
    if (!onSplash && win && win.getAttribute("data-module") === "settings") {
      scrollToSection("aboutCard");
      return;
    }
    floodTo("settings", "set", ev && ev.currentTarget, function () {
      scrollToSection("aboutCard");
    });
  }

  function setSplashChip(id, text, on) {
    var el = $(id);
    if (!el) return;
    var spans = el.querySelectorAll("span");
    if (spans.length > 1) {
      spans[spans.length - 1].textContent = text;
    } else {
      el.textContent = text;
    }
    el.classList.toggle("is-off", on === false);
  }

  function renderSplash(s) {
    /* 光感：主灯状态 + 环境光 */
    if (!hasPrimaryDevice(s)) {
      setSplashChip("splashGlowMain", t("splash_no_lamp"), false);
    } else {
      var power = effectivePower(s);
      var parts = [getPrimaryDisplayName(s)];
      if (power === true) {
        parts.push(t("splash_lamp_on"));
        if (s.last_known_brightness != null && Number.isFinite(Number(s.last_known_brightness))) {
          parts.push(Math.round(Number(s.last_known_brightness)) + "%");
        }
        if (s.last_known_color_temp != null && Number.isFinite(Number(s.last_known_color_temp))) {
          parts.push(Math.round(Number(s.last_known_color_temp)) + "K");
        }
      } else {
        parts.push(power === false ? t("splash_lamp_off") : t("splash_lamp_unknown"));
      }
      setSplashChip("splashGlowMain", parts.join(" · "), power === true);
    }
    var lux = getAmbientLux(s);
    var luxText = lux != null ? t("splash_lux", { lux: Math.round(lux) }) : t("splash_lux_unknown");
    if (s.auto_brightness_enabled) luxText += " · " + t("splash_auto_dim");
    setSplashChip("splashGlowSub", luxText);

    /* 随身：绑定设备是否在身边 + 信号与锁屏延迟 */
    var ble = s.ble || {};
    var devName = ble.active_device_name || ble.device_name || ble.backup_device_name || "";
    var hasDev = !!(ble.device_uuid || ble.selected_id || ble.backup_device_uuid);
    var pres = ble.stage_presence || {};
    if (!hasDev) {
      setSplashChip("splashGuardMain", t("splash_no_ble"), false);
      setSplashChip("splashGuardSub", t("splash_ble_setup"));
    } else if (!ble.enabled) {
      setSplashChip("splashGuardMain", (devName || t("ble_device_current_suffix")) + " · " + t("splash_ble_off"), false);
      setSplashChip("splashGuardSub", t("splash_ble_setup_on"));
    } else {
      var status = ble.paused ? t("splash_ble_paused") : (pres.nearby ? t("splash_ble_near") : t("splash_ble_away"));
      setSplashChip("splashGuardMain", (devName || t("ble_device_current_suffix")) + " · " + status, !!pres.nearby && !ble.paused);
      var sub = [];
      if (ble.rssi != null) sub.push(t("splash_rssi", { rssi: ble.rssi }));
      if (ble.auto_lock_enabled) sub.push(t("splash_lock_delay", { sec: Number(ble.lock_delay || 5) }));
      setSplashChip("splashGuardSub", sub.length ? sub.join(" · ") : t("splash_ble_ready"));
    }
  }

  function normalizeVerTag(raw) {
    if (!raw) return "";
    var cleaned = String(raw).trim().replace(/^[vV]/, "");
    return cleaned ? "v" + cleaned : "";
  }

  function renderVersion(s) {
    var u = (s && s.update) || {};
    var v = normalizeVerTag((s && s.version) || u.current_version) || "v—";
    ["brandVerBtn", "splashVerBtn", "aboutVersionTag"].forEach(function (id) {
      var el = $(id);
      if (el) el.textContent = v;
    });
    var foot = $("footVerBtn");
    if (foot) foot.textContent = "Lumi " + v;

    var badge = $("footUpdateBadge");
    if (badge) {
      var uState = u.state || "idle";
      var latestV = normalizeVerTag(u.latest_version) || "Lumi";
      if (uState === "ready") {
        badge.hidden = false;
        badge.textContent = t("foot_update_ready", { ver: latestV });
      } else if (uState === "available") {
        badge.hidden = false;
        badge.textContent = t("foot_update_available", { ver: latestV });
      } else {
        badge.hidden = true;
        badge.textContent = "";
      }
    }
  }

  /* ==================== State Fetch & Config Helpers ==================== */

  async function fetchState() {
    try {
      var resp = await fetch("/api/state", {
        headers: { "X-LightBar-Token": window.__LIGHTBAR_TOKEN__ || "" },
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

  async function saveConfig(patch, silentToast) {
    try {
      var data = await Client.post("/api/config", patch);
      if (data && data.state) {
        state = data.state;
        render(state);
      } else {
        await fetchState();
      }
      if (!silentToast) showToast(t("saved_toast"));
      return true;
    } catch (_) {
      if (state) render(state);
      return false;
    }
  }

  async function runAction(payload, toastKey) {
    try {
      var data = await Client.post("/api/action", payload);
      if (data && data.state) {
        state = data.state;
        render(state);
      } else {
        if (data && data.update && state) {
          state.update = data.update;
          render(state);
        }
        await fetchState();
      }
      if (toastKey) showToast(t(toastKey));
      return data;
    } catch (_) {
      if (state) render(state);
      return null;
    }
  }

  /* ==================== SVG Curves (Lamp, Display, 24h Rhythm) ==================== */

  /* 与后端 ambient.compute_target_brightness 保持一致：照度从 0 到阈值线性降至最低亮度，超过阈值保持最低 */
  function computeLampTarget(lux, minB, maxB, thresholdLux) {
    var l = Math.max(0, Number(lux) || 0);
    var lo = Math.max(1, Math.min(100, Math.round(Math.min(minB, maxB))));
    var hi = Math.max(lo, Math.min(100, Math.round(Math.max(minB, maxB))));
    var th = Math.max(10, Number(thresholdLux) || 100);
    var ratio = Math.min(1, l / th);
    return Math.round(hi - (hi - lo) * ratio);
  }

  function computeDispTarget(lux, minD, maxD, peakLux) {
    var l = Math.max(0, Number(lux) || 0);
    var lo = Math.min(minD, maxD);
    var hi = Math.max(minD, maxD);
    var pk = Math.max(30, Number(peakLux) || 400);
    var ratio = Math.min(1, Math.sqrt(l / pk));
    return Math.round(lo + (hi - lo) * ratio);
  }

  function renderLampCurve(s) {
    var svg = $("lampCurveSvg");
    if (!svg) return;
    var minB = Number(s.min_brightness != null ? s.min_brightness : 25);
    var maxB = Number(s.max_brightness != null ? s.max_brightness : 85);
    var gateOn = !!s.als_gate_enabled;
    var thLux = Number(s.bright_lux_threshold || 100);
    var curLux = getAmbientLux(s);
    var w = 540, h = 160, padL = 36, padR = 16, padT = 16, padB = 26;
    var pw = w - padL - padR, ph = h - padT - padB;
    var maxX = Math.max(500, Math.ceil((thLux + 120) / 100) * 100);

    function xOf(lx) { return padL + (Math.min(maxX, Math.max(0, lx)) / maxX) * pw; }
    function yOf(b) { return padT + (1 - Math.min(100, Math.max(0, b)) / 100) * ph; }

    var pts = [];
    for (var lx = 0; lx <= maxX; lx += 10) {
      pts.push(xOf(lx).toFixed(1) + "," + yOf(computeLampTarget(lx, minB, maxB, thLux)).toFixed(1));
    }
    var areaPts = xOf(0).toFixed(1) + "," + (padT + ph) + " " + pts.join(" ") + " " + xOf(maxX).toFixed(1) + "," + (padT + ph);
    var gx = xOf(thLux);
    var gateHtml =
      (gateOn
        ? '<rect x="' + gx.toFixed(1) + '" y="' + padT + '" width="' + Math.max(0, xOf(maxX) - gx).toFixed(1) + '" height="' + ph + '" fill="rgba(217,138,28,0.08)"/>'
        : "") +
      '<line x1="' + gx.toFixed(1) + '" y1="' + padT + '" x2="' + gx.toFixed(1) + '" y2="' + (padT + ph) + '" stroke="var(--amber)" stroke-dasharray="4 3" stroke-width="1.3"/>' +
      '<text x="' + gx.toFixed(1) + '" y="' + (h - 7) + '" text-anchor="middle" fill="var(--text-muted)" font-size="11">' + Math.round(thLux) + ' lx</text>';
    var dotHtml = "";
    if (curLux != null) {
      var cx = xOf(curLux);
      var cy = yOf(computeLampTarget(curLux, minB, maxB, thLux));
      dotHtml = '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="5" fill="var(--amber)" stroke="#FFF" stroke-width="1.8"/>';
    }

    svg.innerHTML =
      '<line x1="' + padL + '" y1="' + (padT + ph) + '" x2="' + (w - padR) + '" y2="' + (padT + ph) + '" stroke="var(--border-strong)" stroke-width="1"/>' +
      gateHtml +
      '<polygon points="' + areaPts + '" fill="rgba(217,138,28,0.12)"/>' +
      '<polyline points="' + pts.join(" ") + '" fill="none" stroke="var(--amber)" stroke-width="2.2" stroke-linecap="round"/>' +
      dotHtml +
      '<text x="' + padL + '" y="' + (h - 7) + '" fill="var(--text-muted)" font-size="11">0 lx</text>' +
      '<text x="' + (w - padR) + '" y="' + (h - 7) + '" text-anchor="end" fill="var(--text-muted)" font-size="11">' + maxX + ' lx</text>' +
      '<text x="6" y="' + (padT + 9) + '" fill="var(--text-muted)" font-size="11">100%</text>' +
      '<text x="6" y="' + (padT + ph) + '" fill="var(--text-muted)" font-size="11">0%</text>';
  }

  function renderDisplayCurve(s) {
    var svg = $("displayCurveSvg");
    if (!svg) return;
    var minD = Number(s.display_min_brightness != null ? s.display_min_brightness : 20);
    var maxD = Number(s.display_max_brightness != null ? s.display_max_brightness : 90);
    var peak = Number(s.display_max_lux || 400);
    var curLux = getRawLux(s);
    var w = 540, h = 160, padL = 36, padR = 16, padT = 16, padB = 26;
    var pw = w - padL - padR, ph = h - padT - padB;
    var maxX = Math.max(500, peak);

    function xOf(lx) { return padL + (Math.min(maxX, Math.max(0, lx)) / maxX) * pw; }
    function yOf(b) { return padT + (1 - Math.min(100, Math.max(0, b)) / 100) * ph; }

    var pts = [];
    for (var lx = 0; lx <= maxX; lx += Math.max(10, Math.round(maxX / 50))) {
      pts.push(xOf(lx).toFixed(1) + "," + yOf(computeDispTarget(lx, minD, maxD, peak)).toFixed(1));
    }
    var dotHtml = "";
    if (curLux != null) {
      var cx = xOf(curLux);
      var cy = yOf(computeDispTarget(curLux, minD, maxD, peak));
      dotHtml = '<circle cx="' + cx.toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="5" fill="#5B86B8" stroke="#FFF" stroke-width="1.8"/>';
    }
    svg.innerHTML =
      '<line x1="' + padL + '" y1="' + (padT + ph) + '" x2="' + (w - padR) + '" y2="' + (padT + ph) + '" stroke="var(--border-strong)" stroke-width="1"/>' +
      '<polyline points="' + pts.join(" ") + '" fill="none" stroke="#5B86B8" stroke-width="2.2" stroke-linecap="round"/>' +
      dotHtml +
      '<text x="' + padL + '" y="' + (h - 7) + '" fill="var(--text-muted)" font-size="11">0 lx</text>' +
      '<text x="' + (w - padR) + '" y="' + (h - 7) + '" text-anchor="end" fill="var(--text-muted)" font-size="11">' + maxX + ' lx</text>';
  }

  function parseHhmmMinutes(str, fallbackMin) {
    var m = /^(\d{1,2}):(\d{2})$/.exec(String(str || "").trim());
    if (!m) return fallbackMin;
    var hh = Number(m[1]);
    var mm = Number(m[2]);
    if (!Number.isFinite(hh) || !Number.isFinite(mm) || hh < 0 || hh > 23 || mm < 0 || mm > 59) {
      return fallbackMin;
    }
    return hh * 60 + mm;
  }

  function cosineLerp(a, b, u) {
    var tClamped = Math.max(0, Math.min(1, Number(u) || 0));
    var w = 0.5 * (1.0 - Math.cos(Math.PI * tClamped));
    return a + (b - a) * w;
  }

  function buildRhythmPreviewCurveFromDom() {
    var mStart = parseHhmmMinutes($("rhythmMorningTime") && $("rhythmMorningTime").value, 450);
    var aStart = parseHhmmMinutes($("rhythmAfternoonTime") && $("rhythmAfternoonTime").value, 720);
    var eStart = parseHhmmMinutes($("rhythmEveningTime") && $("rhythmEveningTime").value, 1050);
    var nStart = parseHhmmMinutes($("rhythmNightStartTime") && $("rhythmNightStartTime").value, 1290);
    var nEnd = parseHhmmMinutes($("rhythmNightEndTime") && $("rhythmNightEndTime").value, 1410);

    var dAft = ((aStart - mStart) % 1440 + 1440) % 1440 || 270;
    var dEve = ((eStart - mStart) % 1440 + 1440) % 1440 || 600;
    var dNight = ((nStart - mStart) % 1440 + 1440) % 1440 || 840;
    var dDeep = ((nEnd - mStart) % 1440 + 1440) % 1440 || 960;

    dAft = Math.max(60, Math.min(1080, dAft));
    dEve = Math.max(dAft + 60, Math.min(1200, dEve));
    dNight = Math.max(dEve + 60, Math.min(1320, dNight));
    dDeep = Math.max(dNight + 30, Math.min(1380, dDeep));
    var dawnLead = Math.min(90, Math.max(30, (1440 - dDeep) * 0.45));
    var dDawn = 1440 - dawnLead;

    var ctMorn = Number(($("rhythmMorningCtRange") && $("rhythmMorningCtRange").value) || 5500);
    var capMorn = Number(($("rhythmMorningCapRange") && $("rhythmMorningCapRange").value) || 100);
    var ctAft = Number(($("rhythmAfternoonCtRange") && $("rhythmAfternoonCtRange").value) || 4600);
    var capAft = Number(($("rhythmAfternoonCapRange") && $("rhythmAfternoonCapRange").value) || 100);
    var ctEve = Number(($("rhythmEveningCtRange") && $("rhythmEveningCtRange").value) || 3500);
    var capEve = Number(($("rhythmEveningCapRange") && $("rhythmEveningCapRange").value) || 85);
    var ctNight = Number(($("rhythmNightCtRange") && $("rhythmNightCtRange").value) || 2800);
    var capN0 = Number(($("rhythmNightCapStartRange") && $("rhythmNightCapStartRange").value) || 80);
    var capN1 = Math.min(capN0, Number(($("rhythmNightCapEndRange") && $("rhythmNightCapEndRange").value) || 35));

    var devMinCt = state && state.color_temp_min != null ? Number(state.color_temp_min) : 2700;
    var devMaxCt = state && state.color_temp_max != null ? Number(state.color_temp_max) : 6500;
    var loCt = Math.max(1000, devMinCt);
    var hiCt = Math.max(loCt + 100, devMaxCt);

    var samples = [];
    var count = 49;
    var step = 1440 / (count - 1);
    for (var i = 0; i < count; i++) {
      var mod = i === count - 1 ? 1439.99 : i * step;
      var rel = ((mod - mStart) % 1440 + 1440) % 1440;
      var rawCt, cap;
      if (rel < dAft) {
        var h0 = dAft * 0.6;
        if (rel <= h0) { rawCt = ctMorn; cap = capMorn; }
        else { var u0 = (rel - h0) / Math.max(1, dAft - h0); rawCt = cosineLerp(ctMorn, ctAft, u0); cap = cosineLerp(capMorn, capAft, u0); }
      } else if (rel < dEve) {
        var seg1 = dEve - dAft;
        var h1 = dAft + seg1 * 0.6;
        if (rel <= h1) { rawCt = ctAft; cap = capAft; }
        else { var u1 = (rel - h1) / Math.max(1, dEve - h1); rawCt = cosineLerp(ctAft, ctEve, u1); cap = cosineLerp(capAft, capEve, u1); }
      } else if (rel < dNight) {
        var seg2 = dNight - dEve;
        var h2 = dEve + seg2 * 0.6;
        if (rel <= h2) { rawCt = ctEve; cap = capEve; }
        else { var u2 = (rel - h2) / Math.max(1, dNight - h2); rawCt = cosineLerp(ctEve, ctNight, u2); cap = cosineLerp(capEve, capN0, u2); }
      } else {
        if (rel <= dDeep) {
          var u3 = (rel - dNight) / Math.max(1, dDeep - dNight);
          rawCt = ctNight;
          cap = cosineLerp(capN0, capN1, u3);
        } else if (rel <= dDawn) {
          rawCt = ctNight;
          cap = capN1;
        } else {
          var u4 = (rel - dDawn) / Math.max(1, 1440 - dDawn);
          rawCt = cosineLerp(ctNight, ctMorn, u4);
          cap = cosineLerp(capN1, capMorn, u4);
        }
      }
      samples.push({
        minute: Math.round(i * step * 10) / 10,
        ct: Math.max(loCt, Math.min(hiCt, Math.round(rawCt))),
        cap: Math.max(10, Math.min(100, Math.round(cap))),
      });
    }
    return samples;
  }

  function updateRhythmStagesSummary() {
    var el = $("rhythmStagesSummary");
    if (!el) return;
    /* 时段时间已标在曲线下方，这里只列各时段色温，避免一长串数字 */
    el.textContent =
      $("rhythmMorningCtRange").value + "K → " +
      $("rhythmAfternoonCtRange").value + "K → " +
      $("rhythmEveningCtRange").value + "K → " +
      $("rhythmNightCtRange").value + "K";
  }

  function renderRhythmCurve(s) {
    var svg = $("rhythmCurveSvg");
    if (!svg) return;
    var r = s.rhythm || {};
    var ptsRaw = Array.isArray(r.curve) ? r.curve : (Array.isArray(r.curve_points) ? r.curve_points : []);
    var data = [];
    if (ptsRaw.length > 1) {
      ptsRaw.forEach(function (p) {
        var m = Number(p.minute), c = Number(p.ct);
        if (Number.isFinite(m) && Number.isFinite(c)) data.push([m, c]);
      });
    }
    if (data.length < 2) {
      data = [[0, 2800], [450, 5500], [720, 4600], [1050, 3500], [1290, 2800], [1440, 2800]];
    }

    /* 按实际像素宽度绘制，避免 preserveAspectRatio="none" 把文字横向拉伸 */
    var w = Math.max(320, Math.round(svg.getBoundingClientRect().width || svg.clientWidth || 640));
    var h = 168, padL = 12, padR = 12, padT = 26, padB = 24;
    var pw = w - padL - padR, ph = h - padT - padB;
    svg.setAttribute("viewBox", "0 0 " + w + " " + h);
    svg.setAttribute("preserveAspectRatio", "xMidYMid meet");

    /* 纵轴贴合曲线实际范围（上下各留余量），不再固定 2500–6500K 留大片空白 */
    var ctMin = Infinity, ctMax = -Infinity;
    data.forEach(function (d) { ctMin = Math.min(ctMin, d[1]); ctMax = Math.max(ctMax, d[1]); });
    var span = Math.max(800, ctMax - ctMin);
    var lo = ctMin - span * 0.12, hi = ctMax + span * 0.12;
    function xOfMin(m) { return padL + (Math.min(1440, Math.max(0, m)) / 1440) * pw; }
    function yOfCt(ct) { return padT + (1 - (Math.min(hi, Math.max(lo, ct)) - lo) / (hi - lo)) * ph; }

    /* Catmull-Rom 加密采样，消除 49 点折线的棱角（仍输出 polyline） */
    var raw = data.map(function (d) { return [xOfMin(d[0]), yOfCt(d[1])]; });
    var smooth = [];
    for (var i = 0; i < raw.length - 1; i++) {
      var p0 = raw[Math.max(0, i - 1)], p1 = raw[i], p2 = raw[i + 1], p3 = raw[Math.min(raw.length - 1, i + 2)];
      for (var k = 0; k < 6; k++) {
        var tt = k / 6, tt2 = tt * tt, tt3 = tt2 * tt;
        var yv = 0.5 * ((2 * p1[1]) + (-p0[1] + p2[1]) * tt + (2 * p0[1] - 5 * p1[1] + 4 * p2[1] - p3[1]) * tt2 + (-p0[1] + 3 * p1[1] - 3 * p2[1] + p3[1]) * tt3);
        var yMinSeg = Math.min(p1[1], p2[1]), yMaxSeg = Math.max(p1[1], p2[1]);
        yv = Math.max(yMinSeg, Math.min(yMaxSeg, yv));
        smooth.push([p1[0] + (p2[0] - p1[0]) * tt, yv]);
      }
    }
    smooth.push(raw[raw.length - 1]);
    var linePts = smooth.map(function (p) { return p[0].toFixed(1) + "," + p[1].toFixed(1); }).join(" ");
    var baseY = padT + ph;
    var areaPts = padL.toFixed(1) + "," + baseY + " " + linePts + " " + (padL + pw).toFixed(1) + "," + baseY;

    /* 时段分界与名称 */
    var phases = [
      { key: "rhythm_phase_morning", start: parseHhmmMinutes(s.rhythm_morning_start, 450) },
      { key: "rhythm_phase_afternoon", start: parseHhmmMinutes(s.rhythm_afternoon_start, 720) },
      { key: "rhythm_phase_evening", start: parseHhmmMinutes(s.rhythm_evening_start, 1050) },
      { key: "rhythm_phase_night", start: parseHhmmMinutes(s.rhythm_night_start, 1290) },
    ].sort(function (a, b) { return a.start - b.start; });
    var curPhase = String(r.phase || r.stage || "");
    var marks = "";
    var labels = "";
    var ticks = "";
    phases.forEach(function (ph0, idx) {
      var next = phases[(idx + 1) % phases.length];
      var a = ph0.start, b = next.start > a ? next.start : next.start + 1440;
      var xa = xOfMin(a);
      marks += '<line x1="' + xa.toFixed(1) + '" y1="' + (padT - 4) + '" x2="' + xa.toFixed(1) + '" y2="' + baseY + '" stroke="var(--border)" stroke-width="1"/>';
      ticks += '<text x="' + xa.toFixed(1) + '" y="' + (h - 7) + '" text-anchor="middle" fill="var(--text-muted)" font-size="10.5">' +
        String(Math.floor(a / 60)).padStart(2, "0") + ":" + String(a % 60).padStart(2, "0") + "</text>";
      /* 跨午夜的时段取可见部分中较宽的一半放名称 */
      var segA = a, segB = Math.min(b, 1440);
      if (b > 1440 && (b - 1440) > (1440 - a)) { segA = 0; segB = b - 1440; }
      var segW = xOfMin(segB) - xOfMin(segA);
      var name = t(ph0.key);
      if (segW >= name.length * 7 + 8 || segW >= 64) {
        var isCur = curPhase && ph0.key.indexOf(curPhase) >= 0;
        labels += '<text x="' + ((xOfMin(segA) + xOfMin(segB)) / 2).toFixed(1) + '" y="' + (padT - 10) + '" text-anchor="middle" font-size="10.5" fill="' +
          (isCur ? "var(--amber-text)" : "var(--text-muted)") + '"' + (isCur ? ' font-weight="600"' : "") + ">" + name + "</text>";
      }
    });

    var now = new Date();
    var nowMin = r.minute_of_day != null ? Number(r.minute_of_day) : (now.getHours() * 60 + now.getMinutes());
    var nowCt = Number(r.target_ct || 4600);
    var nx = xOfMin(nowMin), ny = yOfCt(nowCt);
    var tagText = nowCt + "K";
    var tagW = tagText.length * 6.6 + 12;
    var tagX = Math.min(w - padR - tagW, Math.max(padL, nx + 8));
    if (nx + 8 + tagW > w - padR) tagX = nx - 8 - tagW;
    var tagY = ny - 22 < padT ? ny + 8 : ny - 22;

    svg.innerHTML =
      '<defs>' +
        '<linearGradient id="rhythmCtGrad" gradientUnits="userSpaceOnUse" x1="0" y1="' + padT + '" x2="0" y2="' + baseY + '">' +
          '<stop offset="0" stop-color="#7FA7D6"/><stop offset="1" stop-color="#E0952B"/>' +
        '</linearGradient>' +
        '<linearGradient id="rhythmAreaGrad" x1="0" y1="0" x2="0" y2="1">' +
          '<stop offset="0" stop-color="#E0952B" stop-opacity="0.20"/><stop offset="1" stop-color="#E0952B" stop-opacity="0.02"/>' +
        '</linearGradient>' +
      '</defs>' +
      marks +
      '<line x1="' + padL + '" y1="' + baseY + '" x2="' + (w - padR) + '" y2="' + baseY + '" stroke="var(--border-strong)" stroke-width="1"/>' +
      '<polygon class="rhythm-area" points="' + areaPts + '" fill="url(#rhythmAreaGrad)" stroke="none"/>' +
      '<polyline points="' + linePts + '" fill="none" stroke="url(#rhythmCtGrad)" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"/>' +
      '<line x1="' + nx.toFixed(1) + '" y1="' + (padT - 4) + '" x2="' + nx.toFixed(1) + '" y2="' + baseY + '" stroke="var(--amber)" stroke-opacity="0.55" stroke-dasharray="3 3"/>' +
      '<circle cx="' + nx.toFixed(1) + '" cy="' + ny.toFixed(1) + '" r="4.5" fill="var(--amber)" stroke="var(--card-bg)" stroke-width="2"/>' +
      '<rect x="' + tagX.toFixed(1) + '" y="' + tagY.toFixed(1) + '" width="' + tagW.toFixed(1) + '" height="16" rx="8" fill="var(--card-bg)" stroke="var(--border)"/>' +
      '<text x="' + (tagX + tagW / 2).toFixed(1) + '" y="' + (tagY + 11.5).toFixed(1) + '" text-anchor="middle" font-size="10.5" font-weight="600" fill="var(--text)">' + tagText + '</text>' +
      labels +
      '<text x="' + padL + '" y="' + (h - 7) + '" fill="var(--text-muted)" font-size="10.5" opacity="0.7">00</text>' +
      '<text x="' + (w - padR) + '" y="' + (h - 7) + '" text-anchor="end" fill="var(--text-muted)" font-size="10.5" opacity="0.7">24</text>' +
      ticks;
  }

  var rhythmResizeTimer = null;
  if (typeof window.addEventListener === "function") {
    window.addEventListener("resize", function () {
      clearTimeout(rhythmResizeTimer);
      rhythmResizeTimer = setTimeout(function () {
        if (state && activeTab === "rhythm") renderRhythmCurve(state);
      }, 120);
    });
  }

  /* ==================== BLE Custom Dropdown ==================== */

  function getBleSlotOptionButtons(slotKey) {
    var cfg = SLOT_BLE_UI[slotKey || "primary"];
    var menu = $(cfg.menuId);
    if (!menu) return [];
    return Array.prototype.slice.call(menu.querySelectorAll("button.ble-opt-btn")).filter(function (el) {
      return !el.disabled && !el.hidden;
    });
  }

  function closeBleSlotDropdown(slotKey, restoreFocus) {
    var key = slotKey || "primary";
    var cfg = SLOT_BLE_UI[key];
    bleMenuOpenState[key] = false;
    lastBleMenuSigMap[key] = "";
    var menu = $(cfg.menuId);
    var btn = $(cfg.btnId);
    if (menu) menu.hidden = true;
    if (btn) {
      btn.setAttribute("aria-expanded", "false");
      if (restoreFocus) btn.focus();
    }
  }

  function closeAllBleDropdowns() {
    closeBleSlotDropdown("primary");
    closeBleSlotDropdown("backup");
  }

  function renderBleSlotDropdown(slotKey, ble) {
    var cfg = SLOT_BLE_UI[slotKey || "primary"];
    var isBackup = cfg.slot === "backup";
    var menu = $(cfg.menuId);
    var label = $(cfg.labelId);
    var select = $(cfg.selectId);
    if (!menu || !label || !select) return;

    var priId = (ble && (ble.device_uuid || ble.selected_id)) || "";
    var priName = (ble && ble.device_name) || "";
    var bakId = (ble && ble.backup_device_uuid) || "";
    var bakName = (ble && ble.backup_device_name) || "";
    var curId = isBackup ? bakId : priId;
    var curName = isBackup ? bakName : priName;
    var items = (ble && Array.isArray(ble.discovered_devices)) ? ble.discovered_devices : [];

    if (curId) {
      label.textContent = curName || t("ble_device_current_suffix");
    } else {
      label.textContent = t(cfg.placeholderKey);
    }

    select.innerHTML = "";
    var emptyOpt = document.createElement("option");
    emptyOpt.value = "";
    emptyOpt.textContent = t(cfg.placeholderKey);
    select.appendChild(emptyOpt);
    items.forEach(function (item) {
      var devUuid = item.uuid || item.id || "";
      var o = document.createElement("option");
      o.value = devUuid;
      o.textContent = item.name || t("ble_group_unnamed");
      if (devUuid === curId) o.selected = true;
      select.appendChild(o);
    });

    if (!bleMenuOpenState[cfg.slot]) {
      lastBleMenuSigMap[cfg.slot] = "";
      return;
    }

    var menuSig = lang + "|" + cfg.slot + "|" + priId + "|" + bakId + "|" + items.map(function (d) {
      return (d.uuid || d.id || "") + "\0" + (d.name || "") + "\0" + (d.rssi != null ? d.rssi : "");
    }).join("\n");
    if (menuSig === lastBleMenuSigMap[cfg.slot] && menu.children && menu.children.length > 0) {
      return;
    }

    var prevScrollTop = menu.scrollTop || 0;
    var activeEl = document.activeElement;
    var focusedKey = (activeEl && menu.contains(activeEl) && typeof activeEl.getAttribute === "function")
      ? activeEl.getAttribute("data-ble-opt")
      : null;

    menu.innerHTML = "";
    if (curId) {
      var unbindBtn = document.createElement("button");
      unbindBtn.type = "button";
      unbindBtn.className = "ble-opt-btn";
      unbindBtn.setAttribute("role", "option");
      unbindBtn.setAttribute("aria-selected", "false");
      unbindBtn.setAttribute("data-ble-opt", "__unbind__");
      unbindBtn.textContent = t(cfg.unbindKey);
      unbindBtn.addEventListener("click", function () {
        closeBleSlotDropdown(cfg.slot);
        var payload = isBackup
          ? { action: "ble_select_device", slot: "backup", uuid: "", name: "" }
          : { action: "ble_select_device", uuid: "", name: "" };
        runAction(payload, cfg.unboundToastKey);
      });
      menu.appendChild(unbindBtn);
    }

    if (items.length === 0) {
      lastBleMenuSigMap[cfg.slot] = menuSig;
      var emptyDiv = document.createElement("div");
      emptyDiv.className = "ble-group-hdr";
      emptyDiv.textContent = t("ble_dropdown_empty");
      menu.appendChild(emptyDiv);
      return;
    }

    var named = items.filter(function (d) {
      var nm = String(d.name || "");
      return nm && !nm.startsWith("BLE ");
    });
    var unnamed = items.filter(function (d) {
      var nm = String(d.name || "");
      return !nm || nm.startsWith("BLE ");
    });

    function appendGroup(hdrKey, arr) {
      if (!arr.length) return;
      var hdr = document.createElement("div");
      hdr.className = "ble-group-hdr";
      hdr.textContent = t(hdrKey);
      menu.appendChild(hdr);
      arr.forEach(function (d) {
        var devUuid = d.uuid || d.id || "";
        var isSelected = (devUuid === curId);
        var isPrimaryConflict = (isBackup && !!priId && devUuid === priId);
        var isBackupHint = (!isBackup && !!bakId && devUuid === bakId);
        var b = document.createElement("button");
        b.type = "button";
        b.className = "ble-opt-btn" + (isSelected ? " selected" : "") + (isPrimaryConflict ? " is-disabled" : "");
        b.setAttribute("role", "option");
        b.setAttribute("aria-selected", isSelected ? "true" : "false");
        b.setAttribute("data-ble-opt", devUuid);
        if (isPrimaryConflict) {
          b.disabled = true;
          b.setAttribute("aria-disabled", "true");
        }
        var nm = document.createElement("span");
        var suffix = "";
        if (isSelected) {
          suffix = " · " + t("ble_device_current_suffix");
        } else if (isPrimaryConflict) {
          suffix = " · " + t("ble_device_primary_suffix");
        } else if (isBackupHint) {
          suffix = " · " + t("ble_device_backup_suffix");
        }
        nm.textContent = (d.name || t("ble_unnamed_device")) + suffix;
        var rs = document.createElement("span");
        rs.className = "ble-opt-rssi";
        rs.textContent = d.rssi != null ? d.rssi + " dBm" : "";
        b.appendChild(nm);
        b.appendChild(rs);
        b.addEventListener("click", function () {
          if (isPrimaryConflict) return;
          closeBleSlotDropdown(cfg.slot);
          var chosenName = d.name || t("ble_unnamed_device");
          var actionBody = isBackup
            ? { action: "ble_select_device", slot: "backup", uuid: devUuid, name: chosenName }
            : { action: "ble_select_device", uuid: devUuid, name: chosenName };
          Client.post("/api/action", actionBody).then(function (res) {
            if (res && res.state) { state = res.state; render(state); } else { fetchState(); }
            showToast(t(cfg.boundToastKey, { name: chosenName }));
          }).catch(function () {
            if (state) render(state);
          });
        });
        menu.appendChild(b);
      });
    }

    appendGroup("ble_group_named", named);
    appendGroup("ble_group_unnamed", unnamed);
    lastBleMenuSigMap[cfg.slot] = menuSig;
    menu.scrollTop = prevScrollTop;
    if (focusedKey != null) {
      var opts = getBleSlotOptionButtons(cfg.slot);
      var match = opts.filter(function (el) { return el.getAttribute("data-ble-opt") === focusedKey; })[0];
      var fallback = opts.filter(function (el) { return el.classList.contains("selected"); })[0] || opts[0];
      var target = match || fallback;
      if (target && typeof target.focus === "function") {
        try { target.focus({ preventScroll: true }); } catch (_) { target.focus(); }
      }
    }
  }

  /* ==================== Main Single-Source Render ==================== */

  function render(s) {
    if (!s) return;
    var nextLang = I18n.resolveLang(s);
    if (nextLang !== lang) {
      lang = nextLang;
    }
    applyTheme(s);
    applyStaticI18n();
    renderVersion(s);
    var splashEl = $("moduleSplash");
    if (splashEl && !splashEl.hidden) renderSplash(s);

    if (s.pending_dashboard_tab) {
      var targetTab = s.pending_dashboard_tab;
      s.pending_dashboard_tab = null;
      Client.post("/api/action", { action: "clear_pending_tab" }).catch(function () {});
      activateTab(targetTab);
    }

    renderDesktopTab(s);
    renderAutoDrawer(s);
    renderFocusTab(s);
    renderProximityTab(s);
    renderDevicesTab(s);
    renderSettingsTab(s);
  }

  function renderDesktopTab(s) {
    var hasPrimary = hasPrimaryDevice(s);
    var checking = hasPrimary && s.device_online === null;
    var online = hasPrimary && s.device_online === true;
    var rpcUnresponsive = hasPrimary && !!s.lan_rpc_unresponsive;
    var powerVal = s.last_known_power;
    var poweredOn = online && powerVal === true;
    var poweredOff = online && powerVal === false;
    var stateUnknown = online && powerVal !== true && powerVal !== false;
    var canTuneLamp = hasPrimary && online && powerVal === true;
    var ble = s.ble || {};
    var rhythm = s.rhythm || {};
    var signedIn = !!(s.has_credentials || s.mijia_signed_in);
    var curLux = getAmbientLux(s);

    /* 1. Single Ambient Lux Indicator */
    var luxValEl = $("heroLuxValue");
    if (luxValEl) {
      luxValEl.textContent = curLux != null ? Math.round(curLux) + " lx" : "—";
    }
    var clamEl = $("clamshellNote");
    if (clamEl) {
      if (s.clamshell_closed) {
        clamEl.hidden = false;
        clamEl.textContent = s.clamshell_mode_enabled
          ? t("clamshell_closed_note")
          : t("clamshell_closed_blocked_note");
      } else if (s.return_unlock_required) {
        clamEl.hidden = false;
        clamEl.textContent = t("return_unlock_required_note");
      } else {
        clamEl.hidden = true;
        clamEl.textContent = t("clamshell_closed_note");
      }
    }

    /* 2. Contextual Banner (Strict Priority & Honest Tri-State) */
    var banner = $("statusBanner");
    var bDot = $("bannerDot");
    var bTitle = $("bannerTitle");
    var bDesc = $("bannerDesc");
    var bBtn = $("bannerActionBtn");

    if (banner && bTitle && bBtn) {
      bDesc.hidden = true;
      bDot.className = "context-banner-dot";
      bBtn.disabled = false;
      bBtn.setAttribute("aria-busy", "false");

      if (!hasPrimary) {
        banner.hidden = false;
        bTitle.textContent = t("setup_needed_title");
        bDesc.textContent = signedIn ? t("setup_needed_desc_signed") : t("setup_needed_desc");
        bDesc.hidden = false;
        bBtn.textContent = signedIn ? t("pick_device") : t("go_setup");
        bBtn.onclick = function () { activateTab("devices", { scrollId: "mijiaSection" }); };
      } else if (checking) {
        banner.hidden = false;
        bTitle.textContent = t("lamp_checking");
        bBtn.textContent = retryingLamp ? t("retrying_btn") : t("retry_btn");
        bBtn.disabled = retryingLamp;
        bBtn.setAttribute("aria-busy", String(retryingLamp));
        bBtn.onclick = handleRetryLamp;
      } else if (s.away_from_lan) {
        /* 离开灯具局域网时后端同时把 device_online 置为 false，需优先于“离线”分支提示 */
        banner.hidden = false;
        bTitle.textContent = t("lan_paused_notice");
        bBtn.textContent = retryingLamp ? t("retrying_btn") : t("retry_btn");
        bBtn.disabled = retryingLamp;
        bBtn.setAttribute("aria-busy", String(retryingLamp));
        bBtn.onclick = handleRetryLamp;
      } else if (!online) {
        banner.hidden = false;
        bDot.classList.add("offline");
        if (rpcUnresponsive) {
          var uPow = s.unconfirmed_power;
          var baseTitle = uPow && typeof uPow.power === "boolean"
            ? t("lamp_unconfirmed_banner", {
              time: uPow.time || "",
              action: t(uPow.power ? "word_turn_on" : "word_turn_off"),
            })
            : t("lamp_rpc_unresponsive");
          var upText = formatUptime(s.lan_uptime_seconds);
          bTitle.textContent = upText ? (baseTitle + " · " + t("lamp_uptime_tag", { uptime: upText })) : baseTitle;
        } else {
          bTitle.textContent = s.last_online_time
            ? t("lamp_offline_last", { time: s.last_online_time })
            : t("lamp_offline");
        }
        bBtn.textContent = retryingLamp ? t("retrying_btn") : t("retry_btn");
        bBtn.disabled = retryingLamp;
        bBtn.setAttribute("aria-busy", String(retryingLamp));
        bBtn.onclick = handleRetryLamp;
      } else if (ble.enabled && ble.auto_unlock_enabled && !ble.accessibility_trusted) {
        banner.hidden = false;
        bTitle.textContent = t("ax_unlock_notice");
        bBtn.textContent = t("go_settings");
        bBtn.onclick = function () { activateTab("proximity", { scrollId: "bleAuthCard" }); };
      } else {
        banner.hidden = true;
      }
    }

    /* 3. Primary Light Card */
    $("lampTitle").textContent = getPrimaryDisplayName(s);

    var protoPill = $("lampProtoPill");
    if (protoPill) {
      if (hasPrimary) {
        protoPill.hidden = false;
        protoPill.textContent = s.lan_configured ? t("tag_lan") : t("tag_cloud");
      } else {
        protoPill.hidden = true;
      }
    }

    var inGrace = !!(rhythm.manual_grace || rhythm.manual_grace_active);
    var rhythmBadge = $("lampRhythmBadge");
    if (rhythmBadge) {
      if (hasPrimary && online && rhythm.enabled) {
        rhythmBadge.hidden = false;
        rhythmBadge.textContent = inGrace
          ? t("rhythm_pill_grace")
          : t("rhythm_pill_active", { ct: rhythm.target_ct || 4600 });
      } else {
        rhythmBadge.hidden = true;
      }
    }

    var lampCard = $("primaryLightCard");
    var pwrBtn = $("lampPowerBtn");
    var pwrLbl = $("lampPowerLabel");
    if (pwrBtn && pwrLbl) {
      var blindCtl = canBlindControl(s);
      var shownOn = poweredOn || (blindCtl && effectivePower(s) === true);
      pwrBtn.disabled = !hasPrimary || !(online || blindCtl);
      pwrBtn.classList.toggle("is-on", shownOn);
      pwrBtn.classList.toggle("is-unconfirmed", blindCtl);
      pwrBtn.setAttribute("aria-pressed", String(shownOn));
      pwrLbl.textContent = shownOn ? t("power_toggle_on") : t("power_toggle_off");
      if (lampCard) lampCard.classList.toggle("is-lit", !!(online && shownOn));
    }

    var supportsDim = !hasPrimary || s.supports_brightness !== false;
    var supportsCt = !hasPrimary || s.supports_color_temp !== false;
    $("lampNoDimNote").hidden = !(hasPrimary && !supportsDim && !supportsCt);
    /* 未绑定主灯时隐藏调光区，避免展示与任何灯具无关的“上次 54%”陈旧读数 */
    $("lampControlsWrap").hidden = !hasPrimary || !!(!supportsDim && !supportsCt);
    $("lampControlsWrap").classList.toggle("is-muted", !canTuneLamp);

    /* Brightness slider & value (Never fabricate 60% when null; ghost thumb when unknown) */
    var bBlock = $("lampBrightBlock");
    var bSlider = $("lampBrightSlider");
    var bValEl = $("lampBrightVal");
    bBlock.hidden = !supportsDim;
    bSlider.disabled = !canTuneLamp;
    var rawBright = s.last_known_brightness;
    var hasBright = rawBright != null && Number.isFinite(Number(rawBright));
    bBlock.classList.toggle("is-unknown", !hasBright);
    if (!dragging.lampBright) {
      if (hasBright) {
        bSlider.value = String(rawBright);
        bValEl.textContent = online
          ? Math.round(Number(rawBright)) + "%"
          : t("last_reading", { val: Math.round(Number(rawBright)) + "%" });
      } else {
        bValEl.textContent = "—";
      }
    }

    /* Color temp slider & value (Never fabricate 4350K when null; ghost thumb when unknown) */
    var ctBlock = $("lampCtBlock");
    var ctSlider = $("lampCtSlider");
    var ctValEl = $("lampCtVal");
    var ctMin = Number(s.color_temp_min || 2700);
    var ctMax = Number(s.color_temp_max || 6500);
    ctBlock.hidden = !supportsCt;
    ctSlider.min = String(ctMin);
    ctSlider.max = String(ctMax);
    ctSlider.disabled = !canTuneLamp;
    $("lampCtMin").textContent = t("warm_k", { k: ctMin });
    $("lampCtMax").textContent = t("cool_k", { k: ctMax });

    var rawCt = s.last_known_color_temp;
    var hasCt = rawCt != null && Number.isFinite(Number(rawCt));
    ctBlock.classList.toggle("is-unknown", !hasCt);
    if (!dragging.lampCt) {
      if (hasCt) {
        ctSlider.value = String(rawCt);
        ctValEl.textContent = online
          ? Math.round(Number(rawCt)) + " K"
          : t("last_reading", { val: Math.round(Number(rawCt)) + " K" });
      } else {
        ctValEl.textContent = "—";
      }
    }

    /* Scene Preset Buttons */
    var activeScene = (canTuneLamp && s.manual_brightness_override) ? s.active_scene : null;
    ["daily", "work", "rest"].forEach(function (sc) {
      var btn = sc === "daily" ? $("sceneDailyBtn") : (sc === "work" ? $("sceneWorkBtn") : $("sceneRestBtn"));
      if (!btn) return;
      btn.disabled = !canTuneLamp;
      btn.classList.toggle("active", activeScene === sc);
    });

    /* Optional Hardware Modes */
    var hwDetails = $("lampModeDetails");
    var hwGrid = $("lampModeGrid");
    var hwBadge = $("lampModeCurrentBadge");
    if (hwGrid) {
      var modes = Array.isArray(s.supported_modes) ? s.supported_modes : [];
      var hasModes = !!(s.supports_mode && modes.length > 0);
      if (hwDetails) hwDetails.hidden = !hasModes;
      hwGrid.hidden = !hasModes;
      if (hasModes) {
        hwGrid.innerHTML = "";
        var activeModeLabel = "";
        modes.forEach(function (m) {
          var isCur = !!(canTuneLamp && !activeScene && s.last_known_mode === m.value);
          var label = I18n.modeLabel(lang, m.value, m.description || m.desc);
          if (isCur) activeModeLabel = label;
          var mb = document.createElement("button");
          mb.type = "button";
          mb.className = "chip-btn" + (isCur ? " active" : "");
          mb.disabled = !canTuneLamp;
          mb.textContent = label;
          mb.addEventListener("click", function () {
            if (!canTuneLamp) return;
            Client.post("/api/mode", { mode: m.value }).then(function (r) {
              if (r && r.state) { state = r.state; render(state); } else { fetchState(); }
            }).catch(function () {});
          });
          hwGrid.appendChild(mb);
        });
        if (hwBadge) hwBadge.textContent = activeModeLabel;
      } else if (hwBadge) {
        hwBadge.textContent = "";
      }
    }

    /* Lamp Status Note & Independent Lamp Auto Recovery / Sync */
    var noteEl = $("lampModeNote");
    var restoreLampBtn = $("lampManualChip");
    var syncLampBtn = $("lampSyncStateBtn");
    if (syncLampBtn) syncLampBtn.hidden = true;
    var anyLampAutoOn = !!(s.auto_brightness_enabled || rhythm.enabled);
    var graceSec = Number(rhythm.grace_remaining_seconds || 0);
    var hasGrace = !!(rhythm.enabled && inGrace && graceSec > 0);

    if (!hasPrimary) {
      noteEl.textContent = t("setup_needed_desc_short");
      restoreLampBtn.hidden = true;
    } else if (checking) {
      noteEl.textContent = t("lamp_checking");
      restoreLampBtn.hidden = true;
    } else if (!online) {
      /* 顶部横幅已说明离线原因，这里只解释下方读数的含义 */
      if (rpcUnresponsive) {
        var epNote = effectivePower(s);
        noteEl.textContent = epNote === null
          ? t("lamp_rpc_note")
          : t("lamp_unconfirmed_note", { state: t(epNote ? "word_lit" : "word_unlit") });
      } else {
        noteEl.textContent = t("unreachable_desc");
      }
      restoreLampBtn.hidden = true;
    } else if (stateUnknown) {
      noteEl.textContent = t("lamp_state_unknown_sync");
      restoreLampBtn.hidden = true;
      if (syncLampBtn) syncLampBtn.hidden = false;
    } else if (poweredOff) {
      var curLuxHome = getAmbientLux(s);
      var alsTh = s.als_gate_lux != null
        ? Number(s.als_gate_lux)
        : (s.bright_lux_threshold != null ? Number(s.bright_lux_threshold) : 100);
      if (s.auto_enabled && s.als_gate_enabled && curLuxHome != null && curLuxHome >= alsTh) {
        noteEl.textContent = t("lamp_off_als_gated", { lux: Math.round(alsTh) });
      } else {
        noteEl.textContent = t("lamp_off_hint");
      }
      restoreLampBtn.hidden = true;
    } else if (s.manual_brightness_override) {
      if (s.active_scene === "daily" || s.active_scene === "work" || s.active_scene === "rest") {
        noteEl.textContent = t("lamp_manual_scene", { scene: t("scene_" + s.active_scene) });
      } else {
        noteEl.textContent = t("lamp_manual_custom");
      }
      restoreLampBtn.hidden = !anyLampAutoOn;
    } else if (hasGrace) {
      var minsLeft = Math.max(1, Math.ceil(graceSec / 60));
      noteEl.textContent = t("lamp_rhythm_grace_left", { min: minsLeft });
      restoreLampBtn.hidden = false;
    } else if (s.auto_brightness_enabled && rhythm.enabled) {
      noteEl.textContent = t("lamp_auto_following");
      restoreLampBtn.hidden = true;
    } else if (s.auto_brightness_enabled) {
      noteEl.textContent = t("lamp_auto_ambient_only");
      restoreLampBtn.hidden = true;
    } else if (rhythm.enabled) {
      noteEl.textContent = t("lamp_auto_rhythm_only", { ct: rhythm.target_ct || 4600 });
      restoreLampBtn.hidden = true;
    } else {
      noteEl.textContent = t("lamp_auto_off");
      restoreLampBtn.hidden = true;
    }

    /* Multi-Group Quick Control Stack on Desktop */
    var activeGroups = getEffectiveGroups(s).filter(function (g) {
      return countGroupLamps(g, s) > 0;
    });
    var grpStrip = $("homeGroupStrip");
    if (grpStrip) {
      if (activeGroups.length > 0) {
        grpStrip.hidden = false;
        grpStrip.innerHTML = "";
        activeGroups.forEach(function (grp, idx) {
          var row = document.createElement("div");
          row.className = "group-inline-bar";

          var info = document.createElement("div");
          info.className = "group-inline-info";
          var gTitle = document.createElement("span");
          gTitle.className = "group-inline-title";
          gTitle.textContent = grp.name || t("group_title");
          var gCnt = document.createElement("span");
          gCnt.className = "group-inline-count";
          gCnt.textContent = t("group_count_lamps", { n: countGroupLamps(grp, s) });
          info.appendChild(gTitle);
          info.appendChild(gCnt);
          if (grp.sync_with_primary) {
            var syncBadge = document.createElement("span");
            syncBadge.className = "meta-tag ok";
            syncBadge.textContent = t("group_sync_badge");
            info.appendChild(syncBadge);
          }

          var acts = document.createElement("div");
          acts.className = "group-inline-actions";
          var onBtn = document.createElement("button");
          onBtn.type = "button";
          onBtn.className = "chip-btn";
          onBtn.textContent = t("group_all_on");
          onBtn.addEventListener("click", function () {
            runAction({ action: "control_light_group", group_id: grp.id || "", power_on: true });
          });
          var offBtn = document.createElement("button");
          offBtn.type = "button";
          offBtn.className = "chip-btn";
          offBtn.textContent = t("group_all_off");
          offBtn.addEventListener("click", function () {
            runAction({ action: "control_light_group", group_id: grp.id || "", power_on: false });
          });
          acts.appendChild(onBtn);
          acts.appendChild(offBtn);
          if (idx === 0) {
            var cfgBtn = document.createElement("button");
            cfgBtn.type = "button";
            cfgBtn.className = "text-action-btn";
            cfgBtn.setAttribute("data-no-busy", "true");
            cfgBtn.textContent = t("group_manage_short");
            cfgBtn.addEventListener("click", function () {
              activateTab("devices", { scrollId: "lightGroupsSection" });
            });
            acts.appendChild(cfgBtn);
          }

          row.appendChild(info);
          row.appendChild(acts);
          grpStrip.appendChild(row);
        });
      } else {
        grpStrip.hidden = true;
        grpStrip.innerHTML = "";
      }
    }

    /* 4. Conditional External Display Quick Card */
    var extConn = !!s.external_display_connected;
    var dispCard = $("homeDisplayCard");
    var deskGrid = $("deskSecondaryGrid");
    dispCard.hidden = !extConn;
    deskGrid.classList.toggle("has-display", extConn);

    if (extConn) {
      var displays = Array.isArray(s.external_displays) ? s.external_displays : [];
      $("homeDisplayTitle").textContent = displays.length === 1
        ? (displays[0].name || t("ext_display"))
        : t("ext_display");
      var usesGammaOnly = displays.length > 0 && displays.every(function (d) { return d.channel === "gamma"; });
      $("homeDisplayCapBadge").textContent = usesGammaOnly ? t("gamma_software") : t("ddc_hardware");

      var dBright = s.last_display_brightness;
      if (!dragging.homeDisp) {
        if (dBright != null && Number.isFinite(Number(dBright))) {
          $("homeDisplayBrightSlider").value = String(dBright);
          $("homeDisplayBrightVal").textContent = Math.round(Number(dBright)) + "%";
        } else {
          $("homeDisplayBrightVal").textContent = "—";
        }
      }

      var dispAutoOn = !!s.display_auto_brightness_enabled;
      var dispManual = !!s.manual_display_brightness_override;
      if (!dispAutoOn) {
        $("homeDisplayModeNote").textContent = t("display_auto_disabled");
        $("homeDisplayRestoreBtn").hidden = true;
      } else if (dispManual) {
        $("homeDisplayModeNote").textContent = t("display_manual_adjusting");
        $("homeDisplayRestoreBtn").hidden = false;
      } else {
        $("homeDisplayModeNote").textContent = t("display_auto_following");
        $("homeDisplayRestoreBtn").hidden = true;
      }
    }

    /* 5. 3-Row Independent Auto Lighting Switches */
    $("autoEnabledSwitch").checked = !!s.auto_enabled;
    $("autoDimSwitch").checked = !!s.auto_brightness_enabled;
    $("homeRhythmSwitch").checked = !!rhythm.enabled;
  }

  function renderAutoDrawer(s) {
    var ble = s.ble || {};
    $("lockSleepSwitch").checked = !!s.off_on_lock_sleep;
    if ($("clamshellModeSwitch")) {
      $("clamshellModeSwitch").checked = !!s.clamshell_mode_enabled;
    }
    /* 自动开关灯靠什么判断你在不在：随身设备（启用、未暂停、已绑定、开启灯光联动）或键鼠活动 */
    var bleLightTag = $("drawerBleLightState");
    var hasBleDev = !!(ble.device_uuid || ble.selected_id || ble.backup_device_uuid);
    var bleDrivesLight = !!(ble.enabled && !ble.paused && ble.light_sync_enabled && hasBleDev);
    var devLabel = ble.active_device_name || ble.device_name || ble.backup_device_name || t("ble_device_current_suffix");
    bleLightTag.textContent = bleDrivesLight
      ? t("presence_source_ble", { name: devLabel })
      : t("presence_source_hid");
    bleLightTag.className = "presence-source" + (bleDrivesLight ? " ok" : "");
    $("alsGateSwitch").checked = !!s.als_gate_enabled;
    $("lanOnlySwitch").checked = !!s.auto_lan_only;
    $("remoteGuardSwitch").checked = !!s.block_remote_unlock;

    var th = Math.round(Number(s.bright_lux_threshold || 100));
    var gateLux = Math.round(Number(s.als_gate_lux != null ? s.als_gate_lux : th));
    if (!dragging.luxTh) {
      $("brightThresholdRange").value = String(th);
      $("brightThresholdVal").textContent = th + " lx";
    }
    var curLux = getAmbientLux(s);
    var hasLux = curLux != null;
    $("alsGateDesc").textContent = hasLux
      ? t("als_gate_desc", { cur: Math.round(curLux) + " lx", th: gateLux })
      : t("als_gate_desc_nolux", { th: gateLux });

    /* v2.0：「不开灯门槛」与调光曲线的「降到最低亮度的环境光」分开 */
    $("alsThresholdControls").hidden = !s.als_gate_enabled;
    document.querySelectorAll("#luxPresetChips [data-lux]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-lux")) === gateLux);
    });
    var useCurBtn = $("useCurrentLuxBtn");
    if (useCurBtn) {
      useCurBtn.hidden = !hasLux;
      if (hasLux) useCurBtn.textContent = t("use_current_lux", { lux: Math.round(curLux) });
    }

    var minB = Math.round(Number(s.min_brightness != null ? s.min_brightness : 25));
    var maxB = Math.round(Number(s.max_brightness != null ? s.max_brightness : 85));
    if (!dragging.lampRange) {
      $("lampMinRange").value = String(minB);
      $("lampMinVal").textContent = minB + "%";
      $("lampMaxRange").value = String(maxB);
      $("lampMaxVal").textContent = maxB + "%";
    }
    var dispMinB = dragging.lampRange ? Number($("lampMinRange").value) : minB;
    var dispMaxB = dragging.lampRange ? Number($("lampMaxRange").value) : maxB;
    var dispTh = dragging.luxTh ? Number($("brightThresholdRange").value) : th;
    $("lampRangeSummary").textContent = t("ambient_curve_note", { min: dispMinB, max: dispMaxB, th: dispTh });
    $("lampRecBadge").textContent = s.recommended_brightness != null
      ? t("recommended_now", { val: Math.round(Number(s.recommended_brightness)) })
      : "—";

    if (activeTab === "devices") renderLampCurve(s);
  }

  function formatClock(sec) {
    var s = Math.max(0, Math.round(Number(sec) || 0));
    var m = Math.floor(s / 60);
    var r = s % 60;
    return (m < 10 ? "0" : "") + m + ":" + (r < 10 ? "0" : "") + r;
  }

  function renderFocusTab(s) {
    var presence = s.presence || {};
    var focus = s.focus || {};
    var brk = s.break_reminder || s.eye_break || {};
    var rhythm = s.rhythm || {};

    if (!userPickedFocusMin && focus.default_minutes) {
      selectedFocusMin = Number(focus.default_minutes);
    }

    var pKey = "presence_seated_hid";
    if (presence.seated) {
      pKey = presence.source === "ble" ? "presence_seated_ble" : "presence_seated_hid";
    } else if (presence.reason === "remote_active") {
      pKey = "presence_away_remote";
    } else if (presence.reason === "screen_locked") {
      pKey = "presence_away_locked";
    } else if (presence.reason === "display_asleep" || presence.reason === "system_asleep") {
      pKey = "presence_away_sleep";
    } else if (presence.reason === "ble_away") {
      pKey = "presence_away_ble";
    } else {
      pKey = "presence_away_hid";
    }
    var pBadge = $("focusPresenceBadge");
    pBadge.textContent = t(pKey);
    pBadge.className = "meta-tag " + (presence.seated ? "ok" : "");

    /* Focus State */
    var fPhase = focus.state || focus.phase || "idle";
    if (fPhase === "idle") {
      $("focusClockVal").textContent = formatClock(selectedFocusMin * 60);
    } else {
      var rem = fPhase === "resting" ? focus.rest_remaining_seconds : focus.remaining_seconds;
      $("focusClockVal").textContent = formatClock(rem);
    }
    var roundNum = Number(focus.cycle_round || 0);
    var autoCycle = focus.auto_cycle != null ? !!focus.auto_cycle : s.focus_auto_cycle !== false;
    var stateMap = {
      idle: "focus_state_idle",
      running: "focus_state_running",
      paused_away: "focus_state_paused_away",
      paused_manual: "focus_state_paused_manual",
      waiting_resume: "focus_state_waiting_resume",
      resting: "focus_state_resting",
    };
    if (fPhase === "running" && autoCycle && roundNum >= 1) {
      $("focusStateLabel").textContent = t("focus_state_running_round", { n: roundNum });
    } else if (fPhase === "resting" && autoCycle && roundNum >= 1) {
      $("focusStateLabel").textContent = t("focus_state_resting_cycle", { n: roundNum, next: roundNum + 1 });
    } else {
      $("focusStateLabel").textContent = t(stateMap[fPhase] || "focus_state_idle");
    }

    $("focusPresetRow").hidden = fPhase !== "idle";
    $("focusStartBtn").hidden = fPhase !== "idle";
    $("focusPauseBtn").hidden = fPhase !== "running";
    $("focusResumeBtn").hidden = !(fPhase === "paused_manual" || fPhase === "waiting_resume" || fPhase === "paused_away");
    $("focusStopBtn").hidden = fPhase === "idle";

    var isPresetFocus = [25, 45, 60, 90].indexOf(selectedFocusMin) >= 0;
    document.querySelectorAll("#focusPresetRow [data-focus-min]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-focus-min")) === selectedFocusMin);
    });
    var customFocusInput = $("focusCustomMinInput");
    if (customFocusInput && document.activeElement !== customFocusInput) {
      customFocusInput.value = isPresetFocus ? "" : String(selectedFocusMin);
    }

    $("focusStatsLine").textContent = t("focus_stats_today", {
      rounds: focus.today_rounds != null ? focus.today_rounds : 0,
      min: Math.round(Number(focus.today_focus_minutes || 0)),
    });

    var focusLightOn = !!s.focus_light_enabled;
    var focusRestOn = !!s.focus_auto_rest;
    var focusCycleOn = s.focus_auto_cycle !== false;
    $("focusLightSwitch").checked = focusLightOn;
    $("focusAutoRestSwitch").checked = focusRestOn;
    $("focusAutoCycleSwitch").checked = focusCycleOn;

    var focusCtRow = $("focusCtChips");
    if (focusCtRow) focusCtRow.hidden = !focusLightOn;
    var focusRestRow = $("focusRestChips");
    if (focusRestRow) focusRestRow.hidden = !focusRestOn;

    var fCt = Number(s.focus_target_ct || 5000);
    document.querySelectorAll("#focusCtChips [data-focus-ct]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-focus-ct")) === fCt);
    });
    var fRest = Number(s.focus_rest_minutes || 5);
    document.querySelectorAll("#focusRestChips [data-focus-rest]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-focus-rest")) === fRest);
    });

    var focDetSum = $("focusDetailsSummary");
    if (focDetSum) {
      focDetSum.textContent = [
        focusLightOn ? (fCt + "K") : t("state_off"),
        focusRestOn ? (fRest + "m") : t("state_off"),
        focusCycleOn ? t("focus_cycle_short_on") : t("focus_cycle_short_off"),
      ].join(" · ");
    }

    /* Eye Break */
    $("breakEnabledSwitch").checked = !!brk.enabled;
    $("breakDaytimeGlowSwitch").checked = !!s.cue_daytime_glow_enabled;
    var bInterval = Number(s.break_interval_minutes || 20);
    var bDur = Number(s.break_duration_seconds || 20);
    var bReset = Number(s.break_natural_reset_minutes || 3);

    var bSummary = $("breakStatusSummary");
    var bFill = $("breakProgressFill");
    if (!brk.enabled || brk.phase === "disabled") {
      bSummary.textContent = t("break_progress_off");
      bFill.style.width = "0%";
    } else if (brk.phase === "yielded_focus") {
      bSummary.textContent = t("break_progress_yield");
      bFill.style.width = "0%";
    } else if (brk.phase === "resting") {
      bSummary.textContent = t("break_progress_resting", { sec: Math.ceil(Number(brk.rest_remaining_seconds || 0)) });
      bFill.style.width = "100%";
    } else if (brk.phase === "paused_away" || !presence.seated) {
      bSummary.textContent = t("break_progress_away", { reset: bReset });
      var awayPct = Math.min(100, Math.max(0, (Number(brk.accumulated_seconds || 0) / Math.max(60, bInterval * 60)) * 100));
      bFill.style.width = awayPct.toFixed(1) + "%";
    } else {
      var usedSec = Number(brk.accumulated_seconds || 0);
      var usedMin = Math.floor(usedSec / 60);
      var leftSec = Math.max(0, Number(brk.due_in_seconds || 0));
      bSummary.textContent = t("break_progress_running", {
        used: usedMin,
        total: bInterval,
        left: formatClock(leftSec),
      });
      var pct = Math.min(100, Math.max(0, (usedSec / Math.max(60, bInterval * 60)) * 100));
      bFill.style.width = pct.toFixed(1) + "%";
    }

    document.querySelectorAll("#breakIntervalChips [data-break-int]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-break-int")) === bInterval);
    });
    document.querySelectorAll("#breakDurationChips [data-break-dur]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-break-dur")) === bDur);
    });
    document.querySelectorAll("#breakNaturalResetChips [data-break-rst]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-break-rst")) === bReset);
    });
    var brkDetSum = $("breakDetailsSummary");
    if (brkDetSum) {
      brkDetSum.textContent = formatDurationLabel(bReset * 60);
    }

    /* Rhythm */
    var rTag = $("rhythmStateTag");
    if (rTag) {
      rTag.textContent = rhythm.enabled ? t("state_on") : t("state_off");
      rTag.className = "meta-tag" + (rhythm.enabled ? " ok" : "");
    }
    var rGo = $("rhythmGoDeskBtn");
    if (rGo) rGo.hidden = !!rhythm.enabled;
    var inGrace = !!(rhythm.manual_grace || rhythm.manual_grace_active);
    var rGrace = !!(rhythm.enabled && inGrace && Number(rhythm.grace_remaining_seconds || 0) > 0);
    $("rhythmRestoreBtn").hidden = !rGrace;
    if (!rhythm.enabled) {
      $("rhythmNowSub").textContent = t("rhythm_off_summary");
    } else if (rGrace) {
      $("rhythmNowSub").textContent = t("rhythm_grace_summary", {
        min: Math.max(1, Math.ceil(Number(rhythm.grace_remaining_seconds || 0) / 60)),
      });
    } else {
      var phKey = "rhythm_phase_" + (rhythm.phase || "afternoon");
      $("rhythmNowSub").textContent = t("rhythm_now_summary", {
        phase: t(phKey),
        ct: rhythm.target_ct || 4600,
        cap: rhythm.brightness_cap || 100,
      });
    }

    if (!dragging.rhythmStage) {
      $("rhythmMorningTime").value = s.rhythm_morning_start || "07:30";
      $("rhythmMorningCtRange").value = String(s.rhythm_morning_ct || 5500);
      $("rhythmMorningCtVal").textContent = (s.rhythm_morning_ct || 5500) + "K";
      $("rhythmMorningCapRange").value = String(s.rhythm_morning_cap || 100);
      $("rhythmMorningCapVal").textContent = (s.rhythm_morning_cap || 100) + "%";

      $("rhythmAfternoonTime").value = s.rhythm_afternoon_start || "12:00";
      $("rhythmAfternoonCtRange").value = String(s.rhythm_afternoon_ct || 4600);
      $("rhythmAfternoonCtVal").textContent = (s.rhythm_afternoon_ct || 4600) + "K";
      $("rhythmAfternoonCapRange").value = String(s.rhythm_afternoon_cap || 100);
      $("rhythmAfternoonCapVal").textContent = (s.rhythm_afternoon_cap || 100) + "%";

      $("rhythmEveningTime").value = s.rhythm_evening_start || "17:30";
      $("rhythmEveningCtRange").value = String(s.rhythm_evening_ct || 3500);
      $("rhythmEveningCtVal").textContent = (s.rhythm_evening_ct || 3500) + "K";
      $("rhythmEveningCapRange").value = String(s.rhythm_evening_cap || 85);
      $("rhythmEveningCapVal").textContent = (s.rhythm_evening_cap || 85) + "%";

      $("rhythmNightStartTime").value = s.rhythm_night_start || "21:30";
      $("rhythmNightEndTime").value = s.rhythm_night_end || "23:30";
      $("rhythmNightCtRange").value = String(s.rhythm_night_ct || 2800);
      $("rhythmNightCtVal").textContent = (s.rhythm_night_ct || 2800) + "K";
      var nStart = s.rhythm_night_start_cap != null ? s.rhythm_night_start_cap : 80;
      var nEnd = s.rhythm_night_min_cap != null ? s.rhythm_night_min_cap : 35;
      $("rhythmNightCapStartRange").value = String(nStart);
      $("rhythmNightCapEndRange").value = String(nEnd);
      $("rhythmNightCapsVal").textContent = nStart + "%→" + nEnd + "%";
    }
    updateRhythmStagesSummary();

    if (activeTab === "rhythm") renderRhythmCurve(s);
  }

  function renderProximityTab(s) {
    var ble = s.ble || {};
    var curUuid = ble.device_uuid || ble.selected_id || "";
    var backupUuid = ble.backup_device_uuid || "";
    var hasAnyDevice = !!(curUuid || backupUuid);
    var activeRole = ble.active_device_role || "none";
    var sessionRole = ble.session_device_role || activeRole || "none";
    var manualBackup = !!ble.manual_backup_override;
    var displayName = "";
    if (sessionRole === "backup" && backupUuid) {
      displayName = (activeRole === "backup" ? ble.active_device_name : null) || ble.backup_device_name || t("ble_device_current_suffix");
    } else if (curUuid) {
      displayName = ble.device_name || t("ble_device_current_suffix");
    } else if (backupUuid) {
      displayName = ble.backup_device_name || t("ble_device_current_suffix");
    }
    $("bleSelectedName").textContent = hasAnyDevice ? displayName : t("ble_no_device_selected");

    var connMap = {
      active: "ble_conn_active",
      passive: "ble_conn_passive",
      disconnected: "ble_conn_disconnected",
    };
    $("bleConnModePill").textContent = t(connMap[ble.connection_mode] || "ble_conn_disconnected");
    $("bleRssiPill").textContent = ble.rssi != null ? ble.rssi + " dBm" : "— dBm";

    var rolePill = $("bleActiveRolePill");
    if (rolePill) {
      if (curUuid && backupUuid) {
        if (sessionRole === "backup") {
          rolePill.hidden = false;
          rolePill.textContent = manualBackup
            ? t("ble_active_role_backup_manual")
            : (ble.auto_backup_reason === "primary_watch_locked"
                ? t("ble_active_role_backup_charging")
                : t("ble_active_role_backup"));
        } else if (sessionRole === "primary") {
          rolePill.hidden = false;
          rolePill.textContent = t("ble_active_role_primary");
        } else if (sessionRole === "pending") {
          rolePill.hidden = false;
          rolePill.textContent = t("ble_active_role_pending");
        } else {
          rolePill.hidden = true;
        }
      } else if (activeRole === "backup" && backupUuid) {
        rolePill.hidden = false;
        rolePill.textContent = t("ble_active_role_backup");
      } else {
        rolePill.hidden = true;
      }
    }

    var switchRoleBtn = $("bleSwitchSessionRoleBtn");
    if (switchRoleBtn) {
      var canSwitchRole = !!(ble.enabled && curUuid && backupUuid);
      switchRoleBtn.hidden = !canSwitchRole;
      if (canSwitchRole) {
        var isBackupSession = sessionRole === "backup";
        switchRoleBtn.textContent = isBackupSession ? t("ble_switch_to_primary_btn") : t("ble_switch_to_backup_btn");
        switchRoleBtn.setAttribute("data-target-role", isBackupSession ? "auto" : "backup");
      }
    }

    var bleStateNow = !ble.enabled ? "off" : (ble.paused ? "paused" : "on");
    document.querySelectorAll("#bleStateSeg [data-ble-state]").forEach(function (b) {
      var on = b.getAttribute("data-ble-state") === bleStateNow;
      b.classList.toggle("active", on);
      b.setAttribute("aria-checked", String(on));
    });
    $("blePausedTag").hidden = !(ble.enabled && ble.paused);
    $("bleActionRows").classList.toggle("is-muted", !ble.enabled || !!ble.paused);
    $("bleWakeSwitch").checked = !!ble.wake_on_proximity;
    $("bleAutoUnlockSwitch").checked = !!ble.auto_unlock_enabled;
    $("bleAutoLockSwitch").checked = !!ble.auto_lock_enabled;
    var guardEnabled = !!ble.away_lock_guard_enabled;
    $("bleAwayLockGuardSwitch").checked = guardEnabled;
    $("bleAwayLockGuardIntervalRow").hidden = !guardEnabled;
    document.querySelectorAll("#bleAwayLockGuardIntervalChips [data-val]").forEach(function (b) {
      b.classList.toggle(
        "active",
        Number(b.getAttribute("data-val")) === Number(ble.away_lock_guard_interval_minutes || 5)
      );
    });
    $("bleLightSyncSwitch").checked = !!ble.light_sync_enabled;

    var count = Array.isArray(ble.discovered_devices) ? ble.discovered_devices.length : 0;
    if (ble.scanning) {
      $("bleScanHint").textContent = count > 0
        ? t("ble_scanning_count_hint", { n: count })
        : t("ble_scanning_hint");
    } else {
      $("bleScanHint").textContent = count > 0
        ? t("ble_scan_idle_count_hint", { n: count })
        : t("ble_scan_idle_hint");
    }
    renderBleSlotDropdown("primary", ble);
    renderBleSlotDropdown("backup", ble);

    /* Keychain & Permissions */
    var pwSet = !!ble.has_password;
    /* Saved but unreadable: app was re-signed/updated, keychain ACL no longer trusts it. */
    var pwUnreadable = pwSet && ble.password_readable === false;
    $("blePwBadge").textContent = pwUnreadable ? t("ble_pw_resave_needed")
      : (pwSet ? t("ble_pw_saved") : t("ble_pw_missing"));
    $("blePwBadge").className = "meta-tag ml-xs " + ((pwSet && !pwUnreadable) ? "ok" : "warn");
    $("bleSetPwBtn").textContent = pwSet ? t("ble_pw_update_btn") : t("ble_pw_set_btn");
    $("bleClearPwBtn").hidden = !pwSet;
    $("blePwResaveHint").hidden = !pwUnreadable;

    var axOk = !!ble.accessibility_trusted;
    $("bleAxBadge").textContent = axOk ? t("ble_ax_ok") : t("ble_ax_missing");
    $("bleAxBadge").className = "meta-tag ml-xs " + (axOk ? "ok" : "warn");
    $("bleReqAxBtn").hidden = axOk;
    $("bleAxRegrantHint").hidden = axOk;

    var btState = ble.bluetooth_state || "unknown";
    var btOk = btState === "poweredOn" || btState === "powered_on";
    var btKey = btOk ? "ble_bt_ok"
      : ((btState === "poweredOff" || btState === "powered_off") ? "ble_bt_off"
      : (btState === "unauthorized" ? "ble_bt_unauth" : "ble_bt_unknown"));
    $("bleBtBadge").textContent = t(btKey);
    $("bleBtBadge").className = "meta-tag ml-xs " + (btOk ? "ok" : "warn");

    /* 4-Stage Diagnostics (inside collapsible details) */
    var sig = ble.stage_signal || {};
    var pres = ble.stage_presence || {};
    var rdy = ble.stage_unlock_ready || {};
    var ures = ble.stage_unlock_result || {};
    var s1 = $("bleStage1Val"), s2 = $("bleStage2Val"), s3 = $("bleStage3Val"), s4 = $("bleStage4Val");

    if (!ble.enabled) {
      s1.textContent = t("ble_s1_disabled");
      s2.textContent = t("ble_s2_inactive");
      s3.textContent = t("ble_s3_disabled");
    } else if (!hasAnyDevice) {
      s1.textContent = t("ble_s1_no_device");
      s2.textContent = t("ble_s2_inactive");
      s3.textContent = t("ble_s3_no_device");
    } else {
      if (sig.detected && sig.rssi != null) {
        var backupLabel = ble.active_device_name || ble.backup_device_name || "";
        s1.textContent = (activeRole === "backup" && backupLabel)
          ? t("ble_s1_detected_backup", { name: backupLabel, rssi: sig.rssi })
          : t("ble_s1_detected", { rssi: sig.rssi });
      } else {
        s1.textContent = t("ble_s1_searching");
      }
      s2.textContent = pres.nearby
        ? (pres.leaving_countdown != null && pres.leaving_countdown > 0
          ? t("ble_s2_leaving", { sec: Math.ceil(pres.leaving_countdown) })
          : t("ble_s2_nearby"))
        : t("ble_s2_away");

      var blk = rdy.status || "";
      var blkMap = {
        paused: "ble_s3_paused",
        auto_unlock_off: "ble_s3_unlock_off",
        wake_without_unlocking: "ble_s3_wake_only",
        password_missing: "ble_s3_pw_missing",
        accessibility_missing: "ble_s3_ax_missing",
        keychain_access_denied: "ble_s3_keychain_denied",
        manual_lock: "ble_s3_manual_lock",
        unlock_attempt_failed: "ble_s3_failed_halt",
        not_nearby: "ble_s3_not_nearby",
        standby_unlocked: "ble_s3_standby",
        conditions_met: "ble_s3_met",
      };
      s3.textContent = blkMap[blk]
        ? t(blkMap[blk])
        : (rdy.ready ? t("ble_s3_met") : t("ble_s3_standby"));
    }
    s4.textContent = ures.last_verified_at
      ? t("ble_s4_verified", { time: ures.last_verified_at })
      : t("ble_s4_idle");

    $("bleStage1").className = "diag-stage" + (sig.detected ? " ok" : "");
    $("bleStage2").className = "diag-stage" + (pres.nearby ? " ok" : "");
    $("bleStage3").className = "diag-stage" + ((rdy.ready || rdy.prereqs_ok) ? " ok" : "");

    if (!dragging.bleRssi) {
      var ur = Number(ble.unlock_rssi != null ? ble.unlock_rssi : -60);
      var lr = Number(ble.lock_rssi != null ? ble.lock_rssi : -80);
      $("bleUnlockRssiRange").value = String(ur);
      $("bleUnlockRssiLabel").textContent = ur + " dBm";
      $("bleLockRssiRange").value = String(lr);
      $("bleLockRssiLabel").textContent = lr + " dBm";
    }

    document.querySelectorAll("#bleApproachDelayChips [data-val]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-val")) === Number(ble.approach_delay != null ? ble.approach_delay : 1));
    });
    document.querySelectorAll("#bleLockDelayChips [data-val]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-val")) === Number(ble.lock_delay || 5));
    });
    document.querySelectorAll("#bleTimeoutChips [data-val]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-val")) === Number(ble.signal_timeout || 60));
    });
    document.querySelectorAll("#bleScanMinChips [data-val]").forEach(function (b) {
      b.classList.toggle("active", Number(b.getAttribute("data-val")) === Number(ble.scan_min_rssi || -70));
    });

    var unlockMode = ble.wake_without_unlocking ? "wake" : "password";
    document.querySelectorAll("#bleUnlockModeSeg [data-unlock-mode]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-unlock-mode") === unlockMode);
    });
    $("bleUnlockModeRow").classList.toggle("is-dim", !ble.auto_unlock_enabled);
    $("bleSleepDispSwitch").checked = !!ble.sleep_display_on_lock;
    var lockMethod = ble.use_screensaver ? "screensaver" : "lock";
    document.querySelectorAll("#bleLockMethodSeg [data-lock-method]").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-lock-method") === lockMethod);
    });
    var liveTag = $("bleLiveRssiTag");
    if (liveTag) liveTag.textContent = t("ble_live_rssi", { rssi: ble.rssi != null ? ble.rssi : "—" });
    $("blePauseMediaSwitch").checked = !!ble.pause_now_playing;
    $("blePassiveSwitch").checked = !!ble.passive_mode;
    $("bleNotifyLockSwitch").checked = !!ble.notify_on_lock;
    $("bleEventScriptSwitch").checked = !!ble.run_event_script;
    $("bleScriptRow").hidden = !ble.run_event_script;
  }

  function getAllDeviceServices(s) {
    var rawDevices = Array.isArray(s && s.ui_devices)
      ? s.ui_devices
      : (Array.isArray(s && s.available_devices) ? s.available_devices : []);
    return Client.deviceServices(rawDevices);
  }

  function openGroupComposer(grp) {
    var s = state || {};
    var existingCount = getEffectiveGroups(s).length;
    var preserved = new Map();
    var sel = new Set();
    if (grp && Array.isArray(grp.members)) {
      grp.members.forEach(function (m) {
        if (!m || !m.did || m.enabled === false) return;
        var k = serviceKeyOf(m);
        sel.add(k);
        preserved.set(k, m);
      });
    }
    groupDraft = {
      id: (grp && grp.id) ? String(grp.id) : "",
      name: (grp && grp.name) ? String(grp.name) : "",
      sync_with_primary: grp ? !!grp.sync_with_primary : (existingCount === 0),
      include_primary: grp ? !!grp.include_primary : hasPrimaryDevice(s),
      selectedKeys: sel,
      preservedMembers: preserved,
    };
    var box = $("groupComposerBox");
    if (!box) return;
    box.hidden = false;
    $("groupNameInput").value = groupDraft.name;
    $("groupSyncSwitch").checked = groupDraft.sync_with_primary;
    lastComposerCatalogKey = "";
    renderGroupComposerDevices(s);
    setTimeout(function () {
      box.scrollIntoView({ behavior: "smooth", block: "nearest" });
      try { $("groupNameInput").focus(); } catch (_) {}
    }, 30);
  }

  function closeGroupComposer() {
    groupDraft = null;
    lastComposerCatalogKey = "";
    var box = $("groupComposerBox");
    if (box) box.hidden = true;
  }

  function renderGroupComposerDevices(s) {
    var grid = $("groupComposerDevices");
    if (!grid || !groupDraft) return;
    grid.innerHTML = "";

    var allServices = getAllDeviceServices(s);
    var curDid = (s && s.did) || "";
    var hasPrim = hasPrimaryDevice(s);
    var seenKeys = new Set();

    function makeCheckRow(titleText, metaText, tagText, initialSelected, onToggle) {
      var btn = document.createElement("button");
      btn.type = "button";
      btn.setAttribute("data-no-busy", "true");
      btn.className = "picker-item" + (initialSelected ? " selected" : "");

      var copy = document.createElement("div");
      copy.className = "picker-item-copy";
      var nm = document.createElement("div");
      nm.className = "picker-item-name";
      nm.textContent = titleText;
      var mt = document.createElement("div");
      mt.className = "picker-item-meta";
      mt.textContent = metaText;
      copy.appendChild(nm);
      copy.appendChild(mt);
      btn.appendChild(copy);

      if (tagText) {
        var tg = document.createElement("span");
        tg.className = "meta-tag ok";
        tg.textContent = tagText;
        btn.appendChild(tg);
      }

      var chk = document.createElement("span");
      chk.className = "picker-check";
      chk.textContent = initialSelected ? "✓" : "";
      btn.appendChild(chk);

      btn.addEventListener("click", function () {
        var nextSel = onToggle();
        btn.classList.toggle("selected", nextSel);
        chk.textContent = nextSel ? "✓" : "";
      });
      return btn;
    }

    if (hasPrim) {
      var primSvc = null;
      allServices.forEach(function (d) {
        if (!d.is_secondary_light && d.did === curDid) primSvc = d;
      });
      var primLabel = primSvc ? formatDeviceLabel(primSvc) : getPrimaryDisplayName(s);
      var primMeta = primSvc
        ? (I18n.categoryLabel(lang, primSvc.category) + " · " + I18n.protoLabel(lang, primSvc))
        : (s.lan_configured ? t("tag_lan") : t("tag_cloud"));
      grid.appendChild(
        makeCheckRow(
          primLabel,
          primMeta,
          t("primary_in_group_tag"),
          !!groupDraft.include_primary,
          function () {
            groupDraft.include_primary = !groupDraft.include_primary;
            return groupDraft.include_primary;
          }
        )
      );
    }

    allServices.forEach(function (dev) {
      if (!dev.is_secondary_light && dev.did === curDid) return;
      var k = serviceKeyOf(dev);
      if (seenKeys.has(k)) return;
      seenKeys.add(k);
      groupDraft.preservedMembers.set(k, dev);
      var metaParts = [I18n.categoryLabel(lang, dev.category), I18n.protoLabel(lang, dev)];
      if (dev.online === true) metaParts.push(t("tag_online"));
      else if (dev.online === false) metaParts.push(t("tag_offline"));
      grid.appendChild(
        makeCheckRow(
          formatDeviceLabel(dev),
          metaParts.join(" · "),
          "",
          groupDraft.selectedKeys.has(k),
          function () {
            if (groupDraft.selectedKeys.has(k)) {
              groupDraft.selectedKeys.delete(k);
              return false;
            }
            groupDraft.selectedKeys.add(k);
            return true;
          }
        )
      );
    });

    groupDraft.preservedMembers.forEach(function (m, k) {
      if (seenKeys.has(k)) return;
      seenKeys.add(k);
      grid.appendChild(
        makeCheckRow(
          formatDeviceLabel(m),
          I18n.protoLabel(lang, m),
          "",
          groupDraft.selectedKeys.has(k),
          function () {
            if (groupDraft.selectedKeys.has(k)) {
              groupDraft.selectedKeys.delete(k);
              return false;
            }
            groupDraft.selectedKeys.add(k);
            return true;
          }
        )
      );
    });

    if (!grid.children.length) {
      var em = document.createElement("p");
      em.className = "card-sub";
      em.textContent = t("no_devices_found");
      grid.appendChild(em);
    }
  }

  async function saveGroupComposer() {
    if (!groupDraft || savingGroup) return;
    var s = state || {};
    var allServices = getAllDeviceServices(s);
    var svcMap = new Map();
    allServices.forEach(function (d) {
      if (!d.is_secondary_light && d.did === (s.did || "")) return;
      svcMap.set(serviceKeyOf(d), d);
    });

    var members = [];
    groupDraft.selectedKeys.forEach(function (k) {
      var src = svcMap.get(k) || groupDraft.preservedMembers.get(k);
      if (!src || !src.did) return;
      members.push({
        did: String(src.did),
        name: String(src.name || src.model_label || src.model || src.did),
        model: String(src.model || ""),
        siid: Number(src.siid || 2),
        piid: Number(src.piid || 1),
        enabled: true,
      });
    });

    var incPrim = !!(groupDraft.include_primary && hasPrimaryDevice(s));
    if (!incPrim && members.length === 0) {
      showToast(t("group_all_members_none"));
      return;
    }

    var rawName = ($("groupNameInput").value || "").trim();
    var finalName = rawName || t("group_title");
    var syncOn = !!$("groupSyncSwitch").checked;
    var draftId = groupDraft.id || "";

    savingGroup = true;
    var saveBtn = $("groupSaveBtn");
    if (saveBtn) saveBtn.disabled = true;
    try {
      var res = await runAction(
        {
          action: "save_light_group",
          group: {
            id: draftId,
            name: finalName,
            sync_with_primary: syncOn,
            include_primary: incPrim,
            members: members,
          },
        },
        "group_saved_toast"
      );
      if (res && res.ok) {
        closeGroupComposer();
        if (state) renderDevicesTab(state);
      }
    } finally {
      savingGroup = false;
      if (saveBtn) saveBtn.disabled = false;
    }
  }

  function renderLightGroupsList(s) {
    var listEl = $("lightGroupsList");
    if (!listEl) return;
    listEl.innerHTML = "";

    var groups = getEffectiveGroups(s);
    if (groups.length === 0) {
      var emptyHint = document.createElement("p");
      emptyHint.className = "empty-hint";
      emptyHint.textContent = t("group_empty_cards");
      listEl.appendChild(emptyHint);
      return;
    }

    var primName = getPrimaryDisplayName(s);
    groups.forEach(function (grp) {
      var card = document.createElement("div");
      card.className = "light-group-card";

      var head = document.createElement("div");
      head.className = "light-group-head";

      var titleWrap = document.createElement("div");
      titleWrap.className = "light-group-title-wrap";
      var gName = document.createElement("span");
      gName.className = "light-group-name";
      gName.textContent = grp.name || t("group_title");
      var gCnt = document.createElement("span");
      gCnt.className = "meta-tag";
      gCnt.textContent = t("group_count_lamps", { n: countGroupLamps(grp, s) });
      var gMode = document.createElement("span");
      gMode.className = "meta-tag" + (grp.sync_with_primary ? " ok" : "");
      gMode.textContent = grp.sync_with_primary ? t("group_sync_badge") : t("group_manual_badge");
      titleWrap.appendChild(gName);
      titleWrap.appendChild(gCnt);
      titleWrap.appendChild(gMode);

      var ctrls = document.createElement("div");
      ctrls.className = "light-group-controls";

      var syncWrap = document.createElement("label");
      syncWrap.className = "inline-switch-label";
      var syncText = document.createElement("span");
      syncText.textContent = t("group_sync_short");
      var swSpan = document.createElement("span");
      swSpan.className = "switch";
      var swInput = document.createElement("input");
      swInput.type = "checkbox";
      swInput.checked = !!grp.sync_with_primary;
      swInput.addEventListener("change", function (ev) {
        runAction({
          action: "toggle_light_group_sync",
          group_id: grp.id || "",
          sync_with_primary: ev.target.checked,
        }, "group_saved_toast");
      });
      var swUi = document.createElement("span");
      swUi.className = "switch-ui";
      swSpan.appendChild(swInput);
      swSpan.appendChild(swUi);
      syncWrap.appendChild(syncText);
      syncWrap.appendChild(swSpan);
      ctrls.appendChild(syncWrap);

      var onBtn = document.createElement("button");
      onBtn.type = "button";
      onBtn.className = "chip-btn";
      onBtn.textContent = t("group_all_on");
      onBtn.addEventListener("click", function () {
        runAction({ action: "control_light_group", group_id: grp.id || "", power_on: true });
      });

      var offBtn = document.createElement("button");
      offBtn.type = "button";
      offBtn.className = "chip-btn";
      offBtn.textContent = t("group_all_off");
      offBtn.addEventListener("click", function () {
        runAction({ action: "control_light_group", group_id: grp.id || "", power_on: false });
      });

      var editBtn = document.createElement("button");
      editBtn.type = "button";
      editBtn.className = "chip-btn";
      editBtn.setAttribute("data-no-busy", "true");
      editBtn.textContent = t("group_edit_btn");
      editBtn.addEventListener("click", function () {
        openGroupComposer(grp);
      });

      var delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "chip-btn danger-text";
      delBtn.textContent = t("group_delete_btn");
      delBtn.addEventListener("click", function () {
        if (groupDraft && groupDraft.id === grp.id) closeGroupComposer();
        runAction({ action: "delete_light_group", group_id: grp.id || "" }, "group_deleted_toast");
      });

      ctrls.appendChild(onBtn);
      ctrls.appendChild(offBtn);
      ctrls.appendChild(editBtn);
      ctrls.appendChild(delBtn);

      head.appendChild(titleWrap);
      head.appendChild(ctrls);
      card.appendChild(head);

      var pills = document.createElement("div");
      pills.className = "group-member-pills";
      if (grp.include_primary && hasPrimaryDevice(s)) {
        var pp = document.createElement("span");
        pp.className = "group-member-pill is-primary";
        pp.textContent = primName + " · " + t("primary_in_group_tag");
        pills.appendChild(pp);
      }
      (Array.isArray(grp.members) ? grp.members : []).forEach(function (m) {
        if (!m || m.enabled === false) return;
        var mp = document.createElement("span");
        mp.className = "group-member-pill";
        mp.textContent = m.name || m.model || m.did;
        pills.appendChild(mp);
      });
      card.appendChild(pills);

      listEl.appendChild(card);
    });
  }

  function renderDevicesTab(s) {
    /* 1. Mijia Account, Primary Picker & Multi-Group Composer */
    var signedIn = !!(s.has_credentials || s.mijia_signed_in);
    $("mijiaAccountSub").textContent = signedIn ? t("mijia_signed_in") : t("mijia_not_signed");
    $("qrStartBtn").textContent = signedIn ? t("qr_rescan") : t("qr_start");
    if ($("mijiaLogoutBtn")) {
      $("mijiaLogoutBtn").hidden = !signedIn;
    }

    var qrStatus = s.qr_login_status || "idle";
    var qrActive =
      qrStatus === "loading" ||
      qrStatus === "starting" ||
      qrStatus === "preparing" ||
      qrStatus === "waiting_scan" ||
      qrStatus === "waiting" ||
      qrStatus === "error";
    $("qrFlowBox").hidden = !qrActive;
    if (qrActive) {
      if (qrStatus === "error") {
        $("qrImage").hidden = true;
        $("qrStatusText").textContent = s.qr_error || t("err_unknown");
      } else {
        $("qrImage").hidden = !s.qr_data_url;
        if (s.qr_data_url) $("qrImage").src = s.qr_data_url;
        $("qrStatusText").textContent = (qrStatus === "waiting_scan" || qrStatus === "waiting")
          ? t("qr_waiting")
          : t("qr_preparing");
      }
    }

    var allServices = getAllDeviceServices(s);
    var pList = $("primaryPickerList");
    var curDid = s.did || "";
    pList.innerHTML = "";

    var primaryCandidates = allServices.filter(function (dev) {
      return !dev.is_secondary_light;
    });

    if (primaryCandidates.length === 0) {
      var emptyP = document.createElement("p");
      emptyP.className = "card-sub";
      emptyP.textContent = t("no_devices_found");
      pList.appendChild(emptyP);
    } else {
      primaryCandidates.forEach(function (dev) {
        var isPrimary = dev.did === curDid;
        var pb = document.createElement("button");
        pb.type = "button";
        pb.className = "picker-item" + (isPrimary ? " selected" : "");

        var pLeft = document.createElement("div");
        pLeft.className = "picker-item-copy";
        var pNm = document.createElement("div");
        pNm.className = "picker-item-name";
        pNm.textContent = formatDeviceLabel(dev);

        var pMt = document.createElement("div");
        pMt.className = "picker-item-meta";
        var metaParts = [I18n.categoryLabel(lang, dev.category), I18n.protoLabel(lang, dev)];
        var isOnline = isPrimary && s.device_online != null ? s.device_online === true : dev.online;
        if (isOnline === true) metaParts.push(t("tag_online"));
        else if (isOnline === false) metaParts.push(t("tag_offline"));
        pMt.textContent = metaParts.join(" · ");

        pLeft.appendChild(pNm);
        pLeft.appendChild(pMt);
        pb.appendChild(pLeft);

        if (isPrimary) {
          var pTag = document.createElement("span");
          pTag.className = "meta-tag ok";
          pTag.textContent = t("primary_anchor_tag");
          pb.appendChild(pTag);
        }
        pb.addEventListener("click", function () {
          runAction({ action: "select_primary_device", did: dev.did }, "primary_bound_toast");
        });
        pList.appendChild(pb);
      });
    }

    if (groupDraft) {
      var catalogKey = lang + "|" + curDid + "|" + allServices.map(serviceKeyOf).join(",");
      if (catalogKey !== lastComposerCatalogKey) {
        lastComposerCatalogKey = catalogKey;
        renderGroupComposerDevices(s);
      }
    } else {
      var box = $("groupComposerBox");
      if (box) box.hidden = true;
    }
    renderLightGroupsList(s);

    /* 2. External Display Section */
    var extConn = !!s.external_display_connected;
    var displays = Array.isArray(s.external_displays) ? s.external_displays : [];
    var dispAutoOn = !!s.display_auto_brightness_enabled;
    $("displayEmptyHint").hidden = extConn;
    $("displayControlsWrap").hidden = !extConn;
    $("displaySummarySub").textContent = !extConn
      ? t("ext_none")
      : (displays.length === 1
        ? t("ext_connected_one", { name: displays[0].name || t("ext_display") })
        : t("ext_connected_many", { n: displays.length }));

    if (extConn) {
      var dList = $("displayList");
      dList.innerHTML = "";
      displays.forEach(function (d) {
        var sp = document.createElement("span");
        sp.className = "meta-tag";
        sp.textContent = (d.name || t("ext_display")) + " · " + (d.channel === "gamma" ? t("gamma_software") : t("ddc_hardware"));
        dList.appendChild(sp);
      });
      var dVal = s.last_display_brightness;
      if (!dragging.devDisp) {
        if (dVal != null && Number.isFinite(Number(dVal))) {
          $("displayBrightSlider").value = String(dVal);
          $("displayBrightVal").textContent = Math.round(Number(dVal)) + "%";
        } else {
          $("displayBrightVal").textContent = "—";
        }
      }
      var dMan = !!(dispAutoOn && s.manual_display_brightness_override);
      $("displayManualChip").hidden = !dMan;
      $("displayRestoreBtn").hidden = !dMan;
      $("displaySectionModeNote").textContent = !dispAutoOn
        ? t("display_auto_disabled")
        : (dMan ? t("display_manual_adjusting") : t("display_auto_following"));
      /* 下方已有“跟随环境光”开关，这里只在手动覆盖时提示并提供“恢复自动”，避免同一句话出现两次 */
      $("displaySectionModeFoot").hidden = !dMan;
    }

    $("displayAutoSwitch").checked = dispAutoOn;
    $("displayGammaSwitch").checked = !!s.display_gamma_fallback;

    var minD = Math.round(Number(s.display_min_brightness != null ? s.display_min_brightness : 20));
    var maxD = Math.round(Number(s.display_max_brightness != null ? s.display_max_brightness : 90));
    var pkLux = Math.round(Number(s.display_max_lux || 400));
    if (!dragging.dispCurve) {
      $("dispMinRange").value = String(minD);
      $("dispMinVal").textContent = minD + "%";
      $("dispMaxRange").value = String(maxD);
      $("dispMaxVal").textContent = maxD + "%";
    }
    if (!dragging.dispPeak) { $("dispMaxLuxRange").value = String(pkLux); $("dispMaxLuxVal").textContent = pkLux + " lx"; }
    var shownMinD = dragging.dispCurve ? Number($("dispMinRange").value) : minD;
    var shownMaxD = dragging.dispCurve ? Number($("dispMaxRange").value) : maxD;
    var shownPk = dragging.dispPeak ? Number($("dispMaxLuxRange").value) : pkLux;
    $("displayRangeSummary").textContent = t("display_curve_note", { min: shownMinD, max: shownMaxD, lux: shownPk });
    $("displayRecBadge").textContent = s.recommended_display_brightness != null
      ? t("recommended_now", { val: Math.round(Number(s.recommended_display_brightness)) })
      : "—";
    if (activeTab === "devices") renderDisplayCurve(s);
  }

  function formatBytesMb(bytes) {
    var n = Number(bytes || 0);
    if (!Number.isFinite(n) || n <= 0) return "0.0 MB";
    return (n / (1024 * 1024)).toFixed(1) + " MB";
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

  function formatCheckedTime(rawTs) {
    if (rawTs == null || rawTs === "") return "";
    if (typeof rawTs === "string" && !/^\d+(?:\.\d+)?$/.test(rawTs.trim())) {
      return rawTs.trim();
    }
    var num = Number(rawTs);
    if (!Number.isFinite(num) || num <= 0) return "";
    var ms = num > 1e12 ? num : num * 1000;
    var d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "";
    var hh = String(d.getHours()).padStart(2, "0");
    var mm = String(d.getMinutes()).padStart(2, "0");
    var hm = hh + ":" + mm;
    var now = new Date();
    if (
      d.getFullYear() === now.getFullYear() &&
      d.getMonth() === now.getMonth() &&
      d.getDate() === now.getDate()
    ) {
      return t("update_time_today", { hm: hm });
    }
    var mo = String(d.getMonth() + 1).padStart(2, "0");
    var da = String(d.getDate()).padStart(2, "0");
    return mo + "-" + da + " " + hm;
  }

  function formatUpdateError(u) {
    var raw = u && u.error ? String(u.error).trim() : "";
    if (lang === "en" && raw && /[\u4e00-\u9fff]/.test(raw)) {
      var enByCode = {
        network: "Cannot reach GitHub — check your network connection",
        invalid_response: "Invalid response from update service",
        no_asset: "No compatible installer found for this Mac",
        download: "Failed to download update package",
        size: "Downloaded file size mismatch",
        checksum: "SHA-256 checksum verification failed",
        mount: "Could not mount update disk image",
        no_app: "App bundle not found in update image",
        copy: "Failed to stage new app bundle",
        signature: "Code signature verification failed — install blocked",
        bundle_id: "Bundle identifier mismatch — install blocked",
        version: "App version does not match release tag",
        not_ready: "Update is not ready yet",
        no_bundle: "Not running from Lumi.app — automatic install unavailable",
        permission: "No write permission for the Applications folder",
        launch: "Could not launch update installer",
        busy: "Another update task is already in progress",
      };
      return (u.error_code && enByCode[u.error_code]) || t("update_err_fallback");
    }
    return raw || t("update_err_fallback");
  }

  function renderAboutUpdateCard(s) {
    var u = (s && s.update) || {};
    var uState = u.state || "idle";
    var curVer = normalizeVerTag((s && s.version) || u.current_version) || "v2.0.0";
    var latestVer = normalizeVerTag(u.latest_version) || curVer;
    var checkedText = formatCheckedTime(u.checked_at);
    var pct = calcUpdatePercent(u);
    var canInstall = !!u.can_install;

    var titleText = "";
    var subText = "";
    var btnKey = "update_btn_check";
    var btnDisabled = false;
    var btnAction = "update_check";

    if (uState === "checking") {
      titleText = t("update_title_checking");
      subText = t("update_sub_checking");
      btnKey = "update_btn_checking";
      btnDisabled = true;
      btnAction = "";
    } else if (uState === "up_to_date") {
      titleText = t("update_title_up_to_date");
      subText = checkedText ? t("update_sub_checked", { time: checkedText }) : t("update_sub_latest");
    } else if (uState === "available") {
      titleText = t("update_title_available", { ver: latestVer });
      subText = Number(u.total_bytes || 0) > 0
        ? t("update_sub_available_size", { size: formatBytesMb(u.total_bytes) })
        : t("update_sub_available");
      btnKey = "update_btn_download";
      btnAction = "update_download";
    } else if (uState === "downloading") {
      titleText = t("update_title_downloading", { ver: latestVer, pct: pct });
      if (Number(u.total_bytes || 0) > 0) {
        subText = t("update_sub_downloading_bytes", {
          done: formatBytesMb(u.downloaded_bytes),
          total: formatBytesMb(u.total_bytes),
        });
      } else if (Number(u.downloaded_bytes || 0) > 0) {
        subText = formatBytesMb(u.downloaded_bytes);
      } else {
        subText = t("update_sub_downloading");
      }
      btnKey = "update_btn_downloading";
      btnDisabled = true;
      btnAction = "";
    } else if (uState === "verifying") {
      titleText = t("update_title_verifying", { ver: latestVer });
      subText = t("update_sub_verifying");
      btnKey = "update_btn_verifying";
      btnDisabled = true;
      btnAction = "";
    } else if (uState === "ready") {
      if (canInstall) {
        titleText = t("update_title_ready", { ver: latestVer });
        subText = t("update_sub_ready_install");
        btnKey = "update_btn_install";
        btnAction = "update_install";
      } else {
        titleText = t("update_title_ready_dev", { ver: latestVer });
        subText = t("update_sub_ready_dev");
        btnKey = "update_btn_check";
        btnAction = "update_check";
      }
    } else if (uState === "installing") {
      titleText = t("update_title_installing", { ver: latestVer });
      subText = t("update_sub_installing");
      btnKey = "update_btn_installing";
      btnDisabled = true;
      btnAction = "";
    } else if (uState === "error") {
      titleText = t("update_title_error");
      subText = formatUpdateError(u);
    } else {
      titleText = checkedText ? t("update_title_up_to_date") : t("about_current_ver", { ver: curVer });
      subText = checkedText ? t("update_sub_checked", { time: checkedText }) : t("update_sub_idle");
    }

    var titleEl = $("updateStatusTitle");
    if (titleEl) titleEl.textContent = titleText;
    var subEl = $("updateStatusSub");
    if (subEl) subEl.textContent = subText;

    var showProg = uState === "downloading" || uState === "verifying";
    var progWrap = $("updateProgressWrap");
    var progFill = $("updateProgressFill");
    if (progWrap) progWrap.hidden = !showProg;
    if (progFill) progFill.style.width = (showProg ? pct : 0) + "%";

    var notes = String(u.release_notes || "").trim();
    var notesEl = $("updateNotesBox");
    if (notesEl) {
      notesEl.hidden = !notes;
      notesEl.textContent = notes;
    }

    var actBtn = $("updateActionBtn");
    if (actBtn) {
      actBtn.textContent = t(btnKey);
      actBtn.disabled = btnDisabled;
      actBtn.setAttribute("data-update-action", btnAction);
    }

    var autoSw = $("autoUpdateSwitch");
    if (autoSw) {
      autoSw.checked = s.auto_update_enabled == null ? true : !!s.auto_update_enabled;
    }
  }

  function renderSettingsTab(s) {
    var curLang = s.language || "auto";
    document.querySelectorAll("#langSeg .seg-btn").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-lang") === curLang);
    });
    var curTheme = s.ui_theme || s.theme || "auto";
    document.querySelectorAll("#themeSeg .seg-btn").forEach(function (b) {
      b.classList.toggle("active", b.getAttribute("data-theme") === curTheme);
    });

    $("settingsFocusMenubarSwitch").checked = !!s.menubar_show_focus_timer;
    renderAboutUpdateCard(s);
    var loginSw = $("openAtLoginSwitch");
    if (loginSw) {
      loginSw.checked = !!s.open_at_login;
      loginSw.disabled = s.open_at_login_supported === false;
    }
    var loginDesc = $("openAtLoginDesc");
    if (loginDesc) {
      if (s.open_at_login_supported === false) {
        loginDesc.textContent = t("settings_login_item_app_only");
      } else if (s.open_at_login_requires_approval) {
        loginDesc.textContent = t("settings_login_item_approval");
      } else {
        loginDesc.textContent = t("settings_login_item_desc");
      }
    }

    var pills = $("systemStatusPills");
    if (pills) {
      pills.innerHTML = "";
      var items = [
        [s.lan_configured ? t("status_lan_ready") : t("status_lan_pending"), !!s.lan_configured],
        [s.has_credentials ? t("status_cloud_ready") : t("status_cloud_missing"), !!s.has_credentials],
        [s.remote_active ? t("status_remote_active") : t("status_remote_idle"), !s.remote_active],
        [s.screen_locked ? t("status_screen_locked") : t("status_screen_unlocked"), true],
      ];
      items.forEach(function (it) {
        var sp = document.createElement("span");
        sp.className = "meta-tag " + (it[1] ? "ok" : "");
        sp.textContent = it[0];
        pills.appendChild(sp);
      });
    }
  }

  /* ==================== Event Bindings ==================== */

  function handleRetryLamp() {
    if (retryingLamp) return;
    retryingLamp = true;
    if (state) renderDesktopTab(state);
    Client.post("/api/action", { action: "lan_scan" })
      .then(function (res) {
        if (res && res.state) state = res.state;
        if (!res) return;
        var fb = formatLanProbeFeedback(res);
        showToast(fb.msg, fb.isError);
      })
      .catch(function () {})
      .finally(function () {
        retryingLamp = false;
        if (state) render(state);
        fetchState();
      });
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
    el.addEventListener("input", function () {
      if (opts.guard && !opts.guard()) {
        abortDrag();
        return;
      }
      dragging[opts.dragKey] = true;
      dragSeq[opts.dragKey] = (dragSeq[opts.dragKey] || 0) + 1;
      var val = Number(el.value);
      opts.onInput(val);
      debounce(opts.debounceKey, 180, function () {
        if (opts.guard && !opts.guard()) {
          abortDrag();
          return;
        }
        commit(val);
      });
    });
    el.addEventListener("change", function () {
      if (opts.guard && !opts.guard()) {
        abortDrag();
        return;
      }
      clearTimeout(debounceTimers[opts.debounceKey]);
      var val = Number(el.value);
      opts.onInput(val);
      commit(val);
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

    /* Sidebar Navigation */
    document.querySelectorAll(".nav-btn[data-tab]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        activateTab(btn.getAttribute("data-tab"));
      });
    });

    /* 光感 / 随身：分段切换、首页分屏与版本入口 */
    document.querySelectorAll(".module-seg-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        switchModule(btn.getAttribute("data-module"), btn);
      });
    });
    document.querySelectorAll(".splash-half").forEach(function (half) {
      half.addEventListener("click", function () {
        var mod = half.getAttribute("data-module");
        enterFromSplash(lastModuleTab[mod] || (mod === "guard" ? "proximity" : "lighting"));
      });
    });
    ["brandVerBtn", "footVerBtn", "splashVerBtn", "footUpdateBadge"].forEach(function (id) {
      var el = $(id);
      if (el) el.addEventListener("click", openVersionSettings);
    });
    var brandHome = $("brandHomeBtn");
    if (brandHome) {
      brandHome.addEventListener("click", function (ev) {
        if (ev.target && ev.target.closest && ev.target.closest("#brandVerBtn")) return;
        showSplash(true);
      });
      brandHome.addEventListener("keydown", function (ev) {
        if (ev.target !== brandHome) return;
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          showSplash(true);
        }
      });
    }

    /* Device Quick Section Scroll */
    document.querySelectorAll("[data-scroll-target]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        scrollToSection(btn.getAttribute("data-scroll-target"));
      });
    });

    /* Drawer Open / Close */
    $("openAutoDrawerBtn").addEventListener("click", function () {
      openAutoDrawer();
    });
    $("drawerGoBleBtn").addEventListener("click", function (ev) {
      floodTo("proximity", "guard", ev.currentTarget, function () {
        scrollToSection("bleLightCard");
      });
    });

    /* Primary Light Controls */
    $("lampPowerBtn").addEventListener("click", function () {
      if (!state || !hasPrimaryDevice(state)) return;
      if (state.device_online !== true && !canBlindControl(state)) return;
      var nextOn = effectivePower(state) !== true;
      Client.post("/api/power", { power_on: nextOn })
        .then(function (r) {
          if (r && r.state) { state = r.state; render(state); } else { fetchState(); }
        })
        .catch(function () { if (state) render(state); });
    });

    $("lampRhythmBadge").addEventListener("click", function () {
      if (state && state.rhythm && (state.rhythm.manual_grace || state.rhythm.manual_grace_active)) {
        runAction({ action: "rhythm_restore" }, "rhythm_restored_toast");
      } else {
        activateTab("rhythm");
      }
    });

    bindLiveSlider({
      id: "lampBrightSlider",
      dragKey: "lampBright",
      debounceKey: "lampBright",
      endpoint: "/api/brightness",
      guard: function () {
        return !!(state && hasPrimaryDevice(state) && state.device_online === true && state.last_known_power === true);
      },
      onInput: function (val) {
        $("lampBrightVal").textContent = val + "%";
        $("lampBrightBlock").classList.remove("is-unknown");
      },
      payload: function (val) {
        return { brightness: val };
      },
    });

    bindLiveSlider({
      id: "lampCtSlider",
      dragKey: "lampCt",
      debounceKey: "lampCt",
      endpoint: "/api/color_temp",
      guard: function () {
        return !!(state && hasPrimaryDevice(state) && state.device_online === true && state.last_known_power === true);
      },
      onInput: function (val) {
        $("lampCtVal").textContent = val + " K";
        $("lampCtBlock").classList.remove("is-unknown");
      },
      payload: function (val) {
        return { color_temp: val };
      },
    });

    /* Unified Lumi Scene Presets (日常 / 工作光 / 放松) */
    document.querySelectorAll(".scene-btn[data-scene]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        if (!state || !hasPrimaryDevice(state) || state.device_online !== true || state.last_known_power !== true) return;
        runAction({ action: "apply_scene", scene: btn.getAttribute("data-scene") });
      });
    });

    /* Independent Lamp Auto Recovery & Explicit State Sync */
    $("lampManualChip").addEventListener("click", function () {
      runAction({ action: "restore_lamp_auto" });
    });
    $("lampSyncStateBtn").addEventListener("click", function () {
      runAction({ action: "sync_state" });
    });

    /* Multi-Light-Group Composer Controls */
    $("newLightGroupBtn").addEventListener("click", function () {
      openGroupComposer(null);
    });
    $("groupCancelBtn").addEventListener("click", closeGroupComposer);
    $("groupSaveBtn").addEventListener("click", saveGroupComposer);
    $("groupNameInput").addEventListener("keydown", function (ev) {
      if (ev.key === "Enter") {
        ev.preventDefault();
        saveGroupComposer();
      } else if (ev.key === "Escape") {
        ev.preventDefault();
        closeGroupComposer();
      }
    });
    document.querySelectorAll("#groupNamePresets [data-preset-key]").forEach(function (b) {
      b.addEventListener("click", function () {
        var key = b.getAttribute("data-preset-key");
        var label = t(key);
        $("groupNameInput").value = label;
        if (groupDraft) groupDraft.name = label;
      });
    });
    $("groupSelectAllBtn").addEventListener("click", function () {
      if (!groupDraft) return;
      var s = state || {};
      var curDid = s.did || "";
      groupDraft.include_primary = hasPrimaryDevice(s);
      getAllDeviceServices(s).forEach(function (d) {
        if (!d.is_secondary_light && d.did === curDid) return;
        groupDraft.selectedKeys.add(serviceKeyOf(d));
      });
      groupDraft.preservedMembers.forEach(function (_, k) {
        groupDraft.selectedKeys.add(k);
      });
      renderGroupComposerDevices(s);
    });
    $("groupSelectRoomBtn").addEventListener("click", function () {
      if (!groupDraft) return;
      var s = state || {};
      var curDid = s.did || "";
      var allServices = getAllDeviceServices(s);
      var targetRoom = "";
      allServices.forEach(function (d) {
        if (!d.is_secondary_light && d.did === curDid && d.room) {
          targetRoom = d.room;
        }
      });
      if (!targetRoom) {
        allServices.some(function (d) {
          if (d.room) {
            targetRoom = d.room;
            return true;
          }
          return false;
        });
      }
      groupDraft.include_primary = hasPrimaryDevice(s);
      groupDraft.selectedKeys.clear();
      allServices.forEach(function (d) {
        if (!d.is_secondary_light && d.did === curDid) return;
        if (targetRoom ? d.room === targetRoom : d.category !== "plug") {
          groupDraft.selectedKeys.add(serviceKeyOf(d));
        }
      });
      renderGroupComposerDevices(s);
    });
    $("groupClearAllBtn").addEventListener("click", function () {
      if (!groupDraft) return;
      groupDraft.include_primary = false;
      groupDraft.selectedKeys.clear();
      renderGroupComposerDevices(state || {});
    });

    /* External Display Controls (Desktop Quick Card & Devices Section) */
    $("goDisplayTabBtn").addEventListener("click", function () {
      activateTab("devices", { scrollId: "displaySection" });
    });
    bindLiveSlider({
      id: "homeDisplayBrightSlider",
      dragKey: "homeDisp",
      debounceKey: "homeDisp",
      endpoint: "/api/display_brightness",
      onInput: function (val) {
        $("homeDisplayBrightVal").textContent = val + "%";
      },
      payload: function (val) {
        return { brightness: val };
      },
    });
    bindLiveSlider({
      id: "displayBrightSlider",
      dragKey: "devDisp",
      debounceKey: "devDisp",
      endpoint: "/api/display_brightness",
      onInput: function (val) {
        $("displayBrightVal").textContent = val + "%";
      },
      payload: function (val) {
        return { brightness: val };
      },
    });
    $("homeDisplayRestoreBtn").addEventListener("click", function () {
      runAction({ action: "restore_display_auto_brightness" });
    });
    $("displayRestoreBtn").addEventListener("click", function () {
      runAction({ action: "restore_display_auto_brightness" });
    });
    $("scanDisplayBtn").addEventListener("click", function () {
      runAction({ action: "sync_displays" });
    });

    /* 3-Row Independent Auto Lighting Switches */
    $("autoEnabledSwitch").addEventListener("change", function (e) {
      saveConfig({ auto_enabled: e.target.checked });
    });
    $("autoDimSwitch").addEventListener("change", function (e) {
      saveConfig({ auto_brightness_enabled: e.target.checked });
    });
    $("homeRhythmSwitch").addEventListener("change", function (e) {
      saveConfig({ rhythm_enabled: e.target.checked });
    });

    /* Drawer Fine-Tuning Rules */
    $("lockSleepSwitch").addEventListener("change", function (e) {
      saveConfig({ off_on_lock_sleep: e.target.checked });
    });
    if ($("clamshellModeSwitch")) {
      $("clamshellModeSwitch").addEventListener("change", function (e) {
        saveConfig({ clamshell_mode_enabled: e.target.checked });
      });
    }
    $("alsGateSwitch").addEventListener("change", function (e) {
      saveConfig({ als_gate_enabled: e.target.checked });
    });
    $("lanOnlySwitch").addEventListener("change", function (e) {
      saveConfig({ auto_lan_only: e.target.checked });
    });
    $("remoteGuardSwitch").addEventListener("change", function (e) {
      saveConfig({ block_remote_unlock: e.target.checked });
    });

    document.querySelectorAll("#luxPresetChips [data-lux]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ als_gate_lux: Number(b.getAttribute("data-lux")) });
      });
    });
    $("useCurrentLuxBtn").addEventListener("click", function () {
      var cur = getAmbientLux(state);
      if (cur != null) {
        saveConfig({ als_gate_lux: Math.max(20, Math.min(600, Math.round(cur))) });
      }
    });
    function commitLuxThreshold(v) {
      var seq = (dragSeq.luxTh || 0) + 1;
      dragSeq.luxTh = seq;
      saveConfig({ bright_lux_threshold: v }).then(function (ok) {
        if (seq === dragSeq.luxTh) {
          dragging.luxTh = false;
          if (!ok && state) render(state);
          flushDeferredRefresh();
        }
      });
    }

    function updateLuxThresholdPreview(v) {
      $("brightThresholdVal").textContent = v + " lx";
      var minV = Number($("lampMinRange").value || 25);
      var maxV = Number($("lampMaxRange").value || 85);
      $("lampRangeSummary").textContent = t("ambient_curve_note", { min: minV, max: maxV, th: v });
      if (state) {
        renderLampCurve(Object.assign({}, state, {
          bright_lux_threshold: v,
          min_brightness: minV,
          max_brightness: maxV,
        }));
      }
    }

    $("brightThresholdRange").addEventListener("input", function (e) {
      dragging.luxTh = true;
      dragSeq.luxTh = (dragSeq.luxTh || 0) + 1;
      var v = Number(e.target.value);
      updateLuxThresholdPreview(v);
      debounce("luxTh", 260, function () { commitLuxThreshold(v); });
    });
    $("brightThresholdRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.luxTh);
      dragging.luxTh = true;
      var v = Number(e.target.value);
      updateLuxThresholdPreview(v);
      commitLuxThreshold(v);
    });

    function commitLampRange(minV, maxV) {
      var seq = (dragSeq.lampRange || 0) + 1;
      dragSeq.lampRange = seq;
      saveConfig({ min_brightness: minV, max_brightness: maxV }).then(function (ok) {
        if (seq === dragSeq.lampRange) {
          dragging.lampRange = false;
          if (!ok && state) render(state);
          flushDeferredRefresh();
        }
      });
    }

    function applyLampMinLive(rawVal) {
      var v = Math.min(95, Math.max(1, Math.round(Number(rawVal) || 1)));
      var maxV = Math.max(v + 5, Number($("lampMaxRange").value || 85));
      if (maxV > 100) {
        maxV = 100;
        v = Math.min(v, 95);
      }
      $("lampMinRange").value = String(v);
      $("lampMinVal").textContent = v + "%";
      $("lampMaxRange").value = String(maxV);
      $("lampMaxVal").textContent = maxV + "%";
      var thV = Number($("brightThresholdRange").value || 100);
      $("lampRangeSummary").textContent = t("ambient_curve_note", { min: v, max: maxV, th: thV });
      if (state) {
        renderLampCurve(Object.assign({}, state, {
          min_brightness: v,
          max_brightness: maxV,
          bright_lux_threshold: thV,
        }));
      }
      return [v, maxV];
    }

    function applyLampMaxLive(rawVal) {
      var v = Math.max(5, Math.min(100, Math.round(Number(rawVal) || 85)));
      var minV = Math.min(v - 5, Number($("lampMinRange").value || 25));
      if (minV < 1) {
        minV = 1;
        v = Math.max(v, 5);
      }
      $("lampMaxRange").value = String(v);
      $("lampMaxVal").textContent = v + "%";
      $("lampMinRange").value = String(minV);
      $("lampMinVal").textContent = minV + "%";
      var thV = Number($("brightThresholdRange").value || 100);
      $("lampRangeSummary").textContent = t("ambient_curve_note", { min: minV, max: v, th: thV });
      if (state) {
        renderLampCurve(Object.assign({}, state, {
          min_brightness: minV,
          max_brightness: v,
          bright_lux_threshold: thV,
        }));
      }
      return [minV, v];
    }

    $("lampMinRange").addEventListener("input", function (e) {
      dragging.lampRange = true;
      dragSeq.lampRange = (dragSeq.lampRange || 0) + 1;
      var pair = applyLampMinLive(e.target.value);
      debounce("lampRange", 260, function () { commitLampRange(pair[0], pair[1]); });
    });
    $("lampMinRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.lampRange);
      dragging.lampRange = true;
      var pair = applyLampMinLive(e.target.value);
      commitLampRange(pair[0], pair[1]);
    });
    $("lampMaxRange").addEventListener("input", function (e) {
      dragging.lampRange = true;
      dragSeq.lampRange = (dragSeq.lampRange || 0) + 1;
      var pair = applyLampMaxLive(e.target.value);
      debounce("lampRange", 260, function () { commitLampRange(pair[0], pair[1]); });
    });
    $("lampMaxRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.lampRange);
      dragging.lampRange = true;
      var pair = applyLampMaxLive(e.target.value);
      commitLampRange(pair[0], pair[1]);
    });

    /* Focus, Break & Rhythm Controls */
    document.querySelectorAll("#focusPresetRow [data-focus-min]").forEach(function (b) {
      b.addEventListener("click", function () {
        var seq = ++focusPickSeq;
        userPickedFocusMin = true;
        selectedFocusMin = Number(b.getAttribute("data-focus-min"));
        pendingFocusCommitMin = selectedFocusMin;
        $("focusCustomMinInput").value = "";
        if (state) renderFocusTab(state);
        saveConfig({ focus_default_minutes: selectedFocusMin }, true).finally(function () {
          if (seq === focusPickSeq) {
            userPickedFocusMin = false;
            pendingFocusCommitMin = null;
            if (state) renderFocusTab(state);
          }
        });
      });
    });

    function commitCustomFocusMin(rawVal) {
      var inputEl = $("focusCustomMinInput");
      if (!inputEl) return;
      var trimmed = String(rawVal == null ? "" : rawVal).trim();
      var isPreset = [25, 45, 60, 90].indexOf(selectedFocusMin) >= 0;
      if (!trimmed) {
        inputEl.value = isPreset ? "" : String(selectedFocusMin);
        return;
      }
      var parsed = Number(trimmed);
      if (!Number.isFinite(parsed)) {
        inputEl.value = isPreset ? "" : String(selectedFocusMin);
        showToast(t("focus_custom_invalid"), true);
        return;
      }
      var clamped = Math.max(5, Math.min(240, Math.round(parsed)));
      var clampedIsPreset = [25, 45, 60, 90].indexOf(clamped) >= 0;
      inputEl.value = clampedIsPreset ? "" : String(clamped);
      if (
        clamped === pendingFocusCommitMin ||
        (pendingFocusCommitMin == null &&
          clamped === selectedFocusMin &&
          state &&
          state.focus &&
          Number(state.focus.default_minutes) === clamped)
      ) {
        if (state) renderFocusTab(state);
        return;
      }
      var seq = ++focusPickSeq;
      userPickedFocusMin = true;
      pendingFocusCommitMin = clamped;
      selectedFocusMin = clamped;
      if (state) renderFocusTab(state);
      saveConfig({ focus_default_minutes: clamped }, true).then(function (ok) {
        if (seq === focusPickSeq) {
          userPickedFocusMin = false;
          pendingFocusCommitMin = null;
          if (state) renderFocusTab(state);
          if (!ok && inputEl && document.activeElement === inputEl && inputEl.value === (clampedIsPreset ? "" : String(clamped))) {
            var revIsPreset = [25, 45, 60, 90].indexOf(selectedFocusMin) >= 0;
            inputEl.value = revIsPreset ? "" : String(selectedFocusMin);
          }
        }
      });
    }

    $("focusCustomMinInput").addEventListener("change", function (e) {
      commitCustomFocusMin(e.target.value);
    });
    $("focusCustomMinInput").addEventListener("keydown", function (e) {
      if (e.key === "Enter") {
        e.preventDefault();
        commitCustomFocusMin(e.target.value);
        e.target.blur();
      }
    });
    $("focusStartBtn").addEventListener("click", function () {
      if (focusStarting) return;
      var customEl = $("focusCustomMinInput");
      if (customEl && String(customEl.value || "").trim() !== "") {
        commitCustomFocusMin(customEl.value);
      }
      focusStarting = true;
      runAction({ action: "focus_start", minutes: selectedFocusMin }).finally(function () {
        focusStarting = false;
      });
    });
    $("focusPauseBtn").addEventListener("click", function () {
      runAction({ action: "focus_pause" });
    });
    $("focusResumeBtn").addEventListener("click", function () {
      runAction({ action: "focus_resume" });
    });
    $("focusStopBtn").addEventListener("click", function () {
      runAction({ action: "focus_stop" });
    });
    $("focusLightSwitch").addEventListener("change", function (e) {
      var ctRow = $("focusCtChips");
      if (ctRow) ctRow.hidden = !e.target.checked;
      saveConfig({ focus_light_enabled: e.target.checked });
    });
    document.querySelectorAll("#focusCtChips [data-focus-ct]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ focus_target_ct: Number(b.getAttribute("data-focus-ct")) });
      });
    });
    $("focusAutoRestSwitch").addEventListener("change", function (e) {
      var restRow = $("focusRestChips");
      if (restRow) restRow.hidden = !e.target.checked;
      saveConfig({ focus_auto_rest: e.target.checked });
    });
    $("focusAutoCycleSwitch").addEventListener("change", function (e) {
      saveConfig({ focus_auto_cycle: e.target.checked });
    });
    document.querySelectorAll("#focusRestChips [data-focus-rest]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ focus_rest_minutes: Number(b.getAttribute("data-focus-rest")) });
      });
    });
    $("settingsFocusMenubarSwitch").addEventListener("change", function (e) {
      saveConfig({ menubar_show_focus_timer: e.target.checked });
    });

    $("breakEnabledSwitch").addEventListener("change", function (e) {
      saveConfig({ break_enabled: e.target.checked });
    });
    $("breakResetBtn").addEventListener("click", function () {
      runAction({ action: "break_reset" });
    });
    document.querySelectorAll("#breakIntervalChips [data-break-int]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ break_interval_minutes: Number(b.getAttribute("data-break-int")) });
      });
    });
    document.querySelectorAll("#breakDurationChips [data-break-dur]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ break_duration_seconds: Number(b.getAttribute("data-break-dur")) });
      });
    });
    document.querySelectorAll("#breakNaturalResetChips [data-break-rst]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ break_natural_reset_minutes: Number(b.getAttribute("data-break-rst")) });
      });
    });
    $("breakDaytimeGlowSwitch").addEventListener("change", function (e) {
      saveConfig({ cue_daytime_glow_enabled: e.target.checked });
    });

    $("rhythmGoDeskBtn").addEventListener("click", function () {
      activateTab("lighting", { scrollId: "autoLightingCard" });
    });
    $("rhythmRestoreBtn").addEventListener("click", function () {
      runAction({ action: "rhythm_restore" }, "rhythm_restored_toast");
    });

    var _RHYTHM_TIME_RE = /^(?:[01]\d|2[0-3]):[0-5]\d$/;
    var RHYTHM_TIME_FIELDS = {
      rhythmMorningTime: ["rhythm_morning_start", "07:30"],
      rhythmAfternoonTime: ["rhythm_afternoon_start", "12:00"],
      rhythmEveningTime: ["rhythm_evening_start", "17:30"],
      rhythmNightStartTime: ["rhythm_night_start", "21:30"],
      rhythmNightEndTime: ["rhythm_night_end", "23:30"],
    };

    function readValidRhythmTime(id) {
      var meta = RHYTHM_TIME_FIELDS[id];
      var el = $(id);
      var raw = el ? String(el.value || "").trim() : "";
      if (_RHYTHM_TIME_RE.test(raw)) return raw;
      var fallback = (state && meta && state[meta[0]]) || (meta ? meta[1] : "00:00");
      if (el) el.value = fallback;
      return fallback;
    }

    function saveRhythmStages() {
      var seq = (dragSeq.rhythmStage || 0) + 1;
      dragSeq.rhythmStage = seq;
      saveConfig({
        rhythm_morning_start: readValidRhythmTime("rhythmMorningTime"),
        rhythm_morning_ct: Number($("rhythmMorningCtRange").value),
        rhythm_morning_cap: Number($("rhythmMorningCapRange").value),
        rhythm_afternoon_start: readValidRhythmTime("rhythmAfternoonTime"),
        rhythm_afternoon_ct: Number($("rhythmAfternoonCtRange").value),
        rhythm_afternoon_cap: Number($("rhythmAfternoonCapRange").value),
        rhythm_evening_start: readValidRhythmTime("rhythmEveningTime"),
        rhythm_evening_ct: Number($("rhythmEveningCtRange").value),
        rhythm_evening_cap: Number($("rhythmEveningCapRange").value),
        rhythm_night_start: readValidRhythmTime("rhythmNightStartTime"),
        rhythm_night_end: readValidRhythmTime("rhythmNightEndTime"),
        rhythm_night_ct: Number($("rhythmNightCtRange").value),
        rhythm_night_start_cap: Number($("rhythmNightCapStartRange").value),
        rhythm_night_min_cap: Number($("rhythmNightCapEndRange").value),
      }).then(function (ok) {
        if (seq === dragSeq.rhythmStage) {
          dragging.rhythmStage = false;
          if (!ok && state) render(state);
          flushDeferredRefresh();
        }
      });
    }

    function updateRhythmStageUiFromDom(changedId) {
      if (changedId === "rhythmNightCapStartRange") {
        var sCap = Number($("rhythmNightCapStartRange").value);
        if (Number($("rhythmNightCapEndRange").value) > sCap) {
          $("rhythmNightCapEndRange").value = String(sCap);
        }
      } else if (changedId === "rhythmNightCapEndRange") {
        var eCap = Number($("rhythmNightCapEndRange").value);
        if (Number($("rhythmNightCapStartRange").value) < eCap) {
          $("rhythmNightCapStartRange").value = String(eCap);
        }
      }
      $("rhythmMorningCtVal").textContent = $("rhythmMorningCtRange").value + "K";
      $("rhythmMorningCapVal").textContent = $("rhythmMorningCapRange").value + "%";
      $("rhythmAfternoonCtVal").textContent = $("rhythmAfternoonCtRange").value + "K";
      $("rhythmAfternoonCapVal").textContent = $("rhythmAfternoonCapRange").value + "%";
      $("rhythmEveningCtVal").textContent = $("rhythmEveningCtRange").value + "K";
      $("rhythmEveningCapVal").textContent = $("rhythmEveningCapRange").value + "%";
      $("rhythmNightCtVal").textContent = $("rhythmNightCtRange").value + "K";
      $("rhythmNightCapsVal").textContent = $("rhythmNightCapStartRange").value + "%→" + $("rhythmNightCapEndRange").value + "%";
      updateRhythmStagesSummary();
      if (state) {
        renderRhythmCurve(Object.assign({}, state, {
          rhythm: Object.assign({}, state.rhythm || {}, { curve: buildRhythmPreviewCurveFromDom() }),
        }));
      }
    }

    [
      "rhythmMorningTime", "rhythmAfternoonTime", "rhythmEveningTime",
      "rhythmNightStartTime", "rhythmNightEndTime",
    ].forEach(function (id) {
      var el = $(id);
      if (!el) return;
      el.addEventListener("change", function () {
        var val = String(el.value || "").trim();
        if (!_RHYTHM_TIME_RE.test(val)) {
          readValidRhythmTime(id);
          if (state) renderFocusTab(state);
          return;
        }
        clearTimeout(debounceTimers.rhythmStages);
        dragging.rhythmStage = true;
        dragSeq.rhythmStage = (dragSeq.rhythmStage || 0) + 1;
        updateRhythmStageUiFromDom(id);
        saveRhythmStages();
      });
    });

    [
      "rhythmMorningCtRange", "rhythmMorningCapRange",
      "rhythmAfternoonCtRange", "rhythmAfternoonCapRange",
      "rhythmEveningCtRange", "rhythmEveningCapRange",
      "rhythmNightCtRange", "rhythmNightCapStartRange", "rhythmNightCapEndRange",
    ].forEach(function (id) {
      var el = $(id);
      if (!el) return;
      el.addEventListener("input", function () {
        dragging.rhythmStage = true;
        dragSeq.rhythmStage = (dragSeq.rhythmStage || 0) + 1;
        updateRhythmStageUiFromDom(id);
        debounce("rhythmStages", 320, saveRhythmStages);
      });
      el.addEventListener("change", function () {
        clearTimeout(debounceTimers.rhythmStages);
        dragging.rhythmStage = true;
        updateRhythmStageUiFromDom(id);
        saveRhythmStages();
      });
    });

    /* BLE Proximity & Unlock Controls (Primary + Backup Dropdowns) */
    ["primary", "backup"].forEach(function (slotKey) {
      var slotCfg = SLOT_BLE_UI[slotKey];
      var otherKey = slotKey === "primary" ? "backup" : "primary";
      $(slotCfg.btnId).addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (bleMenuOpenState[otherKey]) {
          closeBleSlotDropdown(otherKey);
        }
        bleMenuOpenState[slotKey] = !bleMenuOpenState[slotKey];
        if (!bleMenuOpenState[slotKey]) lastBleMenuSigMap[slotKey] = "";
        $(slotCfg.menuId).hidden = !bleMenuOpenState[slotKey];
        $(slotCfg.btnId).setAttribute("aria-expanded", String(bleMenuOpenState[slotKey]));
        if (bleMenuOpenState[slotKey] && state) renderBleSlotDropdown(slotKey, state.ble || {});
      });
      $(slotCfg.dropdownId).addEventListener("keydown", function (ev) {
        if (ev.key === "Escape") {
          if (bleMenuOpenState[slotKey]) {
            ev.preventDefault();
            closeBleSlotDropdown(slotKey, true);
          }
          return;
        }
        if (!bleMenuOpenState[slotKey]) {
          if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
            ev.preventDefault();
            if (bleMenuOpenState[otherKey]) {
              closeBleSlotDropdown(otherKey);
            }
            bleMenuOpenState[slotKey] = true;
            $(slotCfg.menuId).hidden = false;
            $(slotCfg.btnId).setAttribute("aria-expanded", "true");
            if (state) renderBleSlotDropdown(slotKey, state.ble || {});
            var opts = getBleSlotOptionButtons(slotKey);
            if (opts.length > 0) {
              var sel = opts.filter(function (o) { return o.classList.contains("selected"); })[0];
              var target = sel || (ev.key === "ArrowDown" ? opts[0] : opts[opts.length - 1]);
              target.focus();
            }
          }
          return;
        }
        var listOpts = getBleSlotOptionButtons(slotKey);
        if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
          if (listOpts.length > 0) {
            ev.preventDefault();
            var curIdx = listOpts.indexOf(document.activeElement);
            var step = ev.key === "ArrowDown" ? 1 : -1;
            var nxt = curIdx < 0
              ? (ev.key === "ArrowDown" ? 0 : listOpts.length - 1)
              : (curIdx + step + listOpts.length) % listOpts.length;
            listOpts[nxt].focus();
          }
        } else if (ev.key === "Home" && listOpts.length > 0) {
          ev.preventDefault();
          listOpts[0].focus();
        } else if (ev.key === "End" && listOpts.length > 0) {
          ev.preventDefault();
          listOpts[listOpts.length - 1].focus();
        } else if (ev.key === "Tab") {
          closeBleSlotDropdown(slotKey, false);
        }
      });
    });
    document.addEventListener("click", function (ev) {
      ["primary", "backup"].forEach(function (slotKey) {
        var cfg = SLOT_BLE_UI[slotKey];
        if (bleMenuOpenState[slotKey] && !$(cfg.dropdownId).contains(ev.target)) {
          closeBleSlotDropdown(slotKey);
        }
      });
    });

    $("bleScanBtn").addEventListener("click", function () {
      bleScanning = true;
      Client.post("/api/action", { action: "ble_scan_start" })
        .then(function () { fetchState(); })
        .catch(function () { bleScanning = false; });
    });
    $("bleLockNowBtn").addEventListener("click", function () {
      runAction({ action: "ble_lock_now" });
    });
    document.querySelectorAll("#bleStateSeg [data-ble-state]").forEach(function (b) {
      b.addEventListener("click", function () {
        var want = b.getAttribute("data-ble-state");
        if (want === "on") saveConfig({ ble_enabled: true, ble_paused: false });
        else if (want === "paused") saveConfig({ ble_enabled: true, ble_paused: true });
        else saveConfig({ ble_enabled: false, ble_paused: false });
      });
    });
    var switchRoleBtn = $("bleSwitchSessionRoleBtn");
    if (switchRoleBtn) {
      switchRoleBtn.addEventListener("click", function () {
        var targetRole = switchRoleBtn.getAttribute("data-target-role") || "backup";
        runAction({ action: "ble_set_session_role", role: targetRole });
      });
    }
    $("bleWakeSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_wake_on_proximity: e.target.checked });
    });
    $("bleAutoUnlockSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_auto_unlock_enabled: e.target.checked });
    });
    $("bleAutoLockSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_auto_lock_enabled: e.target.checked });
    });
    $("bleAwayLockGuardSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_away_lock_guard_enabled: e.target.checked });
    });
    document.querySelectorAll("#bleAwayLockGuardIntervalChips [data-val]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ble_away_lock_guard_interval_minutes: Number(b.getAttribute("data-val")) });
      });
    });
    $("bleLightSyncSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_light_sync_enabled: e.target.checked });
    });

    $("bleSetPwBtn").addEventListener("click", function () {
      Client.post("/api/action", { action: "ble_prompt_password" })
        .then(function () { setTimeout(fetchState, 600); })
        .catch(function () {});
    });
    $("bleClearPwBtn").addEventListener("click", function () {
      runAction({ action: "ble_clear_password" }, "ble_pw_cleared_toast");
    });
    $("bleReqAxBtn").addEventListener("click", function () {
      runAction({ action: "ble_request_accessibility" });
    });
    $("bleOpenAxBtn").addEventListener("click", function () {
      Client.post("/api/action", { action: "ble_open_privacy", pane: "accessibility" }).catch(function () {});
    });
    $("bleOpenBtBtn").addEventListener("click", function () {
      Client.post("/api/action", { action: "ble_open_privacy", pane: "bluetooth" }).catch(function () {});
    });

    function commitBleRssi(unlockV, lockV) {
      var seq = (dragSeq.bleRssi || 0) + 1;
      dragSeq.bleRssi = seq;
      saveConfig({ ble_unlock_rssi: unlockV, ble_lock_rssi: lockV }).then(function (ok) {
        if (seq === dragSeq.bleRssi) {
          dragging.bleRssi = false;
          if (!ok && state) render(state);
          flushDeferredRefresh();
        }
      });
    }

    function applyBleNearRssiLive(rawVal) {
      var v = Math.max(-95, Math.min(-30, Math.round(Number(rawVal) || -60)));
      var lockV = Math.min(v, Number($("bleLockRssiRange").value || -80));
      $("bleUnlockRssiRange").value = String(v);
      $("bleUnlockRssiLabel").textContent = v + " dBm";
      $("bleLockRssiRange").value = String(lockV);
      $("bleLockRssiLabel").textContent = lockV + " dBm";
      return [v, lockV];
    }

    function applyBleAwayRssiLive(rawVal) {
      var v = Math.max(-95, Math.min(-30, Math.round(Number(rawVal) || -80)));
      var nearV = Math.max(v, Number($("bleUnlockRssiRange").value || -60));
      $("bleLockRssiRange").value = String(v);
      $("bleLockRssiLabel").textContent = v + " dBm";
      $("bleUnlockRssiRange").value = String(nearV);
      $("bleUnlockRssiLabel").textContent = nearV + " dBm";
      return [nearV, v];
    }

    $("bleUnlockRssiRange").addEventListener("input", function (e) {
      dragging.bleRssi = true;
      dragSeq.bleRssi = (dragSeq.bleRssi || 0) + 1;
      var pair = applyBleNearRssiLive(e.target.value);
      debounce("bleRssi", 280, function () { commitBleRssi(pair[0], pair[1]); });
    });
    $("bleUnlockRssiRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.bleRssi);
      dragging.bleRssi = true;
      var pair = applyBleNearRssiLive(e.target.value);
      commitBleRssi(pair[0], pair[1]);
    });
    $("bleLockRssiRange").addEventListener("input", function (e) {
      dragging.bleRssi = true;
      dragSeq.bleRssi = (dragSeq.bleRssi || 0) + 1;
      var pair = applyBleAwayRssiLive(e.target.value);
      debounce("bleRssi", 280, function () { commitBleRssi(pair[0], pair[1]); });
    });
    $("bleLockRssiRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.bleRssi);
      dragging.bleRssi = true;
      var pair = applyBleAwayRssiLive(e.target.value);
      commitBleRssi(pair[0], pair[1]);
    });

    document.querySelectorAll("#bleApproachDelayChips [data-val]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ble_approach_delay: Number(b.getAttribute("data-val")) });
      });
    });
    document.querySelectorAll("#bleLockDelayChips [data-val]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ble_lock_delay: Number(b.getAttribute("data-val")) });
      });
    });
    document.querySelectorAll("#bleTimeoutChips [data-val]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ble_signal_timeout: Number(b.getAttribute("data-val")) });
      });
    });
    document.querySelectorAll("#bleScanMinChips [data-val]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ble_scan_min_rssi: Number(b.getAttribute("data-val")) });
      });
    });

    document.querySelectorAll("#bleUnlockModeSeg [data-unlock-mode]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ble_wake_without_unlocking: b.getAttribute("data-unlock-mode") === "wake" });
      });
    });
    $("bleSleepDispSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_sleep_display_on_lock: e.target.checked });
    });
    document.querySelectorAll("#bleLockMethodSeg [data-lock-method]").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ble_use_screensaver: b.getAttribute("data-lock-method") === "screensaver" });
      });
    });
    $("blePauseMediaSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_pause_now_playing: e.target.checked });
    });
    $("blePassiveSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_passive_mode: e.target.checked });
    });
    $("bleNotifyLockSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_notify_on_lock: e.target.checked });
    });
    $("bleEventScriptSwitch").addEventListener("change", function (e) {
      saveConfig({ ble_run_event_script: e.target.checked });
    });

    /* Devices: Mijia & Display Curve */
    $("qrStartBtn").addEventListener("click", function () {
      runAction({ action: "qr_login_start" });
    });
    if ($("mijiaLogoutBtn")) {
      $("mijiaLogoutBtn").addEventListener("click", function () {
        groupDraft = null;
        lastComposerCatalogKey = "";
        runAction({ action: "mijia_logout" }, "mijia_logged_out_toast");
      });
    }
    $("qrCancelBtn").addEventListener("click", function () {
      runAction({ action: "qr_login_cancel" });
    });
    $("refreshDevicesBtn").addEventListener("click", function () {
      runAction({ action: "refresh_devices" });
    });

    $("displayAutoSwitch").addEventListener("change", function (e) {
      saveConfig({ display_auto_brightness_enabled: e.target.checked });
    });
    $("displayGammaSwitch").addEventListener("change", function (e) {
      saveConfig({ display_gamma_fallback: e.target.checked });
    });
    function commitDispCurve(mn, mx) {
      var seq = (dragSeq.dispCurve || 0) + 1;
      dragSeq.dispCurve = seq;
      saveConfig({ display_min_brightness: mn, display_max_brightness: mx }).then(function (ok) {
        if (seq === dragSeq.dispCurve) {
          dragging.dispCurve = false;
          if (!ok && state) render(state);
          flushDeferredRefresh();
        }
      });
    }

    function commitDispPeak(pk) {
      var seq = (dragSeq.dispPeak || 0) + 1;
      dragSeq.dispPeak = seq;
      saveConfig({ display_max_lux: pk }).then(function (ok) {
        if (seq === dragSeq.dispPeak) {
          dragging.dispPeak = false;
          if (!ok && state) render(state);
          flushDeferredRefresh();
        }
      });
    }

    function updateDispCurvePreview(mn, mx, pk) {
      $("displayRangeSummary").textContent = t("display_curve_note", { min: mn, max: mx, lux: pk });
      if (state) {
        renderDisplayCurve(Object.assign({}, state, {
          display_min_brightness: mn,
          display_max_brightness: mx,
          display_max_lux: pk,
        }));
      }
    }

    function applyDispMinLive(rawVal) {
      var v = Math.min(90, Math.max(0, Math.round(Number(rawVal) || 0)));
      var mx = Math.max(v + 5, Number($("dispMaxRange").value || 90));
      if (mx > 100) {
        mx = 100;
        v = Math.min(v, 90);
      }
      $("dispMinRange").value = String(v);
      $("dispMinVal").textContent = v + "%";
      $("dispMaxRange").value = String(mx);
      $("dispMaxVal").textContent = mx + "%";
      updateDispCurvePreview(v, mx, Number($("dispMaxLuxRange").value || 400));
      return [v, mx];
    }

    function applyDispMaxLive(rawVal) {
      var v = Math.max(10, Math.min(100, Math.round(Number(rawVal) || 90)));
      var mn = Math.min(v - 5, Number($("dispMinRange").value || 20));
      if (mn < 0) {
        mn = 0;
        v = Math.max(v, 10);
      }
      $("dispMaxRange").value = String(v);
      $("dispMaxVal").textContent = v + "%";
      $("dispMinRange").value = String(mn);
      $("dispMinVal").textContent = mn + "%";
      updateDispCurvePreview(mn, v, Number($("dispMaxLuxRange").value || 400));
      return [mn, v];
    }

    $("dispMinRange").addEventListener("input", function (e) {
      dragging.dispCurve = true;
      dragSeq.dispCurve = (dragSeq.dispCurve || 0) + 1;
      var pair = applyDispMinLive(e.target.value);
      debounce("dispCurve", 280, function () { commitDispCurve(pair[0], pair[1]); });
    });
    $("dispMinRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.dispCurve);
      dragging.dispCurve = true;
      var pair = applyDispMinLive(e.target.value);
      commitDispCurve(pair[0], pair[1]);
    });
    $("dispMaxRange").addEventListener("input", function (e) {
      dragging.dispCurve = true;
      dragSeq.dispCurve = (dragSeq.dispCurve || 0) + 1;
      var pair = applyDispMaxLive(e.target.value);
      debounce("dispCurve", 280, function () { commitDispCurve(pair[0], pair[1]); });
    });
    $("dispMaxRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.dispCurve);
      dragging.dispCurve = true;
      var pair = applyDispMaxLive(e.target.value);
      commitDispCurve(pair[0], pair[1]);
    });
    $("dispMaxLuxRange").addEventListener("input", function (e) {
      dragging.dispPeak = true;
      dragSeq.dispPeak = (dragSeq.dispPeak || 0) + 1;
      var v = Number(e.target.value);
      $("dispMaxLuxVal").textContent = v + " lx";
      updateDispCurvePreview(Number($("dispMinRange").value || 20), Number($("dispMaxRange").value || 90), v);
      debounce("dispPeak", 280, function () { commitDispPeak(v); });
    });
    $("dispMaxLuxRange").addEventListener("change", function (e) {
      clearTimeout(debounceTimers.dispPeak);
      dragging.dispPeak = true;
      var v = Number(e.target.value);
      $("dispMaxLuxVal").textContent = v + " lx";
      updateDispCurvePreview(Number($("dispMinRange").value || 20), Number($("dispMaxRange").value || 90), v);
      commitDispPeak(v);
    });

    /* Settings Page */
    document.querySelectorAll("#langSeg .seg-btn").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ language: b.getAttribute("data-lang") });
      });
    });
    document.querySelectorAll("#themeSeg .seg-btn").forEach(function (b) {
      b.addEventListener("click", function () {
        saveConfig({ ui_theme: b.getAttribute("data-theme") });
      });
    });
    if ($("updateActionBtn")) {
      $("updateActionBtn").addEventListener("click", function () {
        var btn = $("updateActionBtn");
        var act = btn && btn.getAttribute("data-update-action");
        if (!act || btn.disabled) return;
        runAction({ action: act });
      });
    }
    if ($("autoUpdateSwitch")) {
      $("autoUpdateSwitch").addEventListener("change", function (e) {
        saveConfig({ auto_update_enabled: e.target.checked });
      });
    }
    if ($("openAtLoginSwitch")) {
      $("openAtLoginSwitch").addEventListener("change", function (e) {
        runAction({ action: "toggle_login_item", enabled: !!e.target.checked }).then(function (res) {
          if (res && res.ok) {
            if (res.open_at_login_requires_approval || res.requires_approval) {
              showToast(t("settings_login_item_approval"));
            } else {
              showToast(t(res.open_at_login ? "settings_login_item_on_toast" : "settings_login_item_off_toast"));
            }
          }
        });
      });
    }
    $("probeLanBtn").addEventListener("click", function () {
      runAction({ action: "lan_scan" }).then(function (res) {
        if (!res) return;
        var fb = formatLanProbeFeedback(res);
        showToast(fb.msg, fb.isError);
      });
    });
    $("syncActionBtn").addEventListener("click", function () {
      runAction({ action: "sync_state" }).then(function (res) {
        if (!res) return;
        if (res.online) {
          showToast(t("sync_ok_toast"));
        } else if (res.lan_rpc_unresponsive) {
          var u = formatUptime(res.lan_uptime_seconds);
          showToast(u ? t("retry_rpc_uptime_toast", { uptime: u }) : t("retry_rpc_toast"), true);
        } else {
          showToast(t("sync_offline_toast"), true);
        }
      });
    });
    $("openLogBtn").addEventListener("click", function () {
      Client.post("/api/action", { action: "open_log" }).catch(function () {});
    });
    $("quitAppBtn").addEventListener("click", function () {
      Client.post("/api/action", { action: "quit_app" }).catch(function () {});
    });

    document.addEventListener("visibilitychange", function () {
      syncBleScanForTab(activeTab);
    });
  }

  /* Native AppKit WebView Hooks */
  window.__lbRefresh = requestRefresh;
  window.__lbSelectTab = activateTab;
  window.__lbOpenGroupComposer = openGroupComposer;

  bindEvents();
  var initUrlTab = new URLSearchParams(window.location.search).get("tab");
  if (initUrlTab) {
    activateTab(initUrlTab);
  } else {
    applyModuleForTab(activeTab);
    showSplash();
  }
  fetchState();
  setInterval(function () {
    if (!document.hidden && !Client.isBusy() && !isAnyDragging()) fetchState();
  }, 2400);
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
