/* Shared transport and device-service mapping for both Lumi views. */
(function () {
  "use strict";
  var callbacks = {};
  var queue = Promise.resolve();
  var pending = 0;
  var disabledControls = new Map();
  function busy(value) {
    document.body.setAttribute("aria-busy", String(value));
    if (value) {
      document.querySelectorAll("button:not([data-no-busy]), input:not([data-no-busy]), select:not([data-no-busy])").forEach(function (el) {
        if (!disabledControls.has(el)) disabledControls.set(el, el.disabled);
        el.disabled = true;
      });
    } else {
      disabledControls.forEach(function (disabled, el) { el.disabled = disabled; });
      disabledControls.clear();
    }
    if (callbacks.onBusy) callbacks.onBusy(value);
  }
  async function send(path, payload, quiet) {
    var abort = new AbortController();
    var timer = setTimeout(function () { abort.abort(); }, 18000);
    try {
      var response = await fetch(path, {
        method: "POST",
        headers: {"Content-Type": "application/json", "X-LightBar-Token": window.__LIGHTBAR_TOKEN__ || ""},
        body: JSON.stringify(payload || {}), signal: abort.signal
      });
      var data = await response.json();
      if (!response.ok || data.ok !== true) throw new Error(data.error || "HTTP " + response.status);
      if (data.warning && callbacks.onNotice) callbacks.onNotice(data.warning);
      return data;
    } catch (error) {
      if (!quiet && callbacks.onError) callbacks.onError(error);
      throw error;
    } finally { clearTimeout(timer); }
  }
  function post(path, payload) {
    // Layout, navigation, and background discovery must not disable controls or wait on hardware.
    var quietActions = [
      "popover_resize",
      "clear_pending_tab",
      "ble_scan_start",
      "ble_scan_stop",
      "open_dashboard",
      "open_log",
      "close_popover",
      "ble_open_privacy",
      "ble_prompt_password",
      "wireless_preview_hud"
    ];
    var quiet = payload && quietActions.indexOf(payload.action) >= 0;
    if (quiet) return send(path, payload, true);
    pending += 1;
    busy(true);
    var operation = queue.then(function () { return send(path, payload, false); });
    queue = operation.catch(function () {});
    return operation.finally(function () { pending -= 1; if (!pending) busy(false); });
  }
  function deviceServices(devices) {
    var expanded = [];
    (devices || []).forEach(function (dev) {
      expanded.push(Object.assign({}, dev, {siid: dev.siid || 2, piid: dev.piid || 1}));
      (dev.secondary_services || []).forEach(function (svc) {
        expanded.push(Object.assign({}, dev, {
          siid: svc.on_siid, piid: svc.on_piid, is_secondary_light: true,
          name: (dev.name || dev.model_label) + " · " + svc.name,
          model_label: (dev.model_label || dev.name) + " · " + svc.name,
          secondary_services: []
        }));
      });
    });
    return expanded;
  }
  window.LumiClient = {post: post, deviceServices: deviceServices,
    reading: function (value, suffix) {
      return value == null || !Number.isFinite(Number(value)) ? "—" : String(value) + suffix;
    },
    configure: function (options) { callbacks = options; },
    isBusy: function () { return pending > 0; }};
})();
