import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { MockUIServer } from "./server_harness.mjs";
import { CdpBrowser, checkChromeAvailability } from "./cdp_client.mjs";
import {
  INCLUDE_M1,
  sleep,
  openDashboard,
  openPopover,
  ensureDetailsOpenFor,
  assertNoHorizontalOverflow,
  assertNoTextClipping,
  assertPopoverIntegrity,
  gotoTab,
} from "./helpers.mjs";

const chrome = checkChromeAvailability();

describe(
  "Tier 2: Boundary & Error Cases (T2-01..T2-35; REQ-1..REQ-7)",
  { skip: !chrome.available ? chrome.skipReason : false },
  () => {
    let server;
    let browser;

    before(async () => {
      server = await MockUIServer.start({ preset: "default" });
      browser = await CdpBrowser.launch();
    });

    after(async () => {
      if (browser) await browser.close();
      if (server) await server.close();
    });

    beforeEach(async () => {
      await server.testReset("default");
    });

    // ==================== REQ-1: Popover Boundaries ====================

    it("T2-01: Popover with unpaired preset hides lamp sliders, shows #popGuardCard unbound state, and keeps #popMoreMenu unclipped", async () => {
      await server.testReset("unpaired");
      const page = await openPopover(browser, server);
      try {
        const snap = await page.evaluate(`({
          slidersHidden: document.getElementById("popSlidersWrap").hidden,
          guardVisible: Boolean(document.getElementById("popGuardCard")) && !document.getElementById("popGuardCard").hidden,
          bannerHidden: document.getElementById("popBanner").hidden,
        })`);
        assert.equal(snap.slidersHidden, true);
        assert.equal(snap.guardVisible, true);
        assert.equal(snap.bannerHidden, false);

        await page.click("#popMoreBtn");
        await page.waitFor('!document.getElementById("popMoreMenu").hidden');
        if (INCLUDE_M1) {
          await assertPopoverIntegrity(page, "T2-01 unpaired");
        }
        page.assertZeroErrors("T2-01");
      } finally {
        await page.close();
      }
    });

    it("T2-02: Popover offline + LAN RPC unresponsive shows retry banner and re-enables #popBannerBtn", async () => {
      await server.testReset("rpc_unresponsive");
      const page = await openPopover(browser, server);
      try {
        await page.waitFor('!document.getElementById("popBanner").hidden');
        await page.click("#popBannerBtn");
        await page.waitFor('document.getElementById("popToast").classList.contains("show")');
        await page.waitFor('!document.getElementById("popBannerBtn").disabled', {
          label: "popBannerBtn re-enabled",
        });
        if (INCLUDE_M1) {
          assert.equal(
            await page.evaluate(`document.getElementById("popBannerBtn").getAttribute("aria-busy")`),
            "false",
          );
        }
        page.assertZeroErrors("T2-02");
      } finally {
        await page.close();
      }
    });

    it("T2-03: Popover Escape closes #popMoreMenu first without close_popover; second Escape sends close_popover", async () => {
      const page = await openPopover(browser, server);
      try {
        await page.click("#popMoreBtn");
        await page.waitFor('!document.getElementById("popMoreMenu").hidden');
        await server.testClearLog();

        await page.pressKey("Escape");
        await page.waitFor('document.getElementById("popMoreMenu").hidden');
        assert.equal(await page.evaluate(`document.activeElement?.id`), "popMoreBtn");

        let log = await server.testGetLog();
        assert.equal(log.some((e) => e.action === "close_popover"), false);

        await page.pressKey("Escape");
        await sleep(80);
        log = await server.testGetLog();
        assert.equal(log.some((e) => e.action === "close_popover"), true);
        page.assertZeroErrors("T2-03");
      } finally {
        await page.close();
      }
    });

    it("T2-04: Rapid double-click on #popPowerBtn serializes cleanly without stuck busy state", async () => {
      const page = await openPopover(browser, server);
      try {
        await page.click("#popPowerBtn");
        // Fire a concurrent second write while first may still be in flight
        await page.evaluate(`window.LumiClient.post("/api/power", { power_on: true })`);
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.waitFor('document.body.getAttribute("aria-busy") === "false"');
        assert.equal(
          await page.evaluate(`document.getElementById("popPowerBtn").disabled`),
          false,
        );
        page.assertZeroErrors("T2-04");
      } finally {
        await page.close();
      }
    });

    it("T2-05: Clicking outside #popMoreWrap closes #popMoreMenu; unbound BLE renders clean #popGuardSub prompt", async () => {
      await server.testSetState({
        ble_device_uuid: null,
        ble_device_name: null,
        ble_backup_device_uuid: null,
        ble_backup_device_name: null,
      });
      const page = await openPopover(browser, server);
      try {
        const guardSub = await page.evaluate(`document.getElementById("popGuardSub")?.textContent.trim() || ""`);
        assert.ok(guardSub.length > 0);
        assert.equal(guardSub.includes("undefined"), false);
        assert.equal(guardSub.includes("null"), false);

        await page.click("#popMoreBtn");
        await page.waitFor('!document.getElementById("popMoreMenu").hidden');
        await page.click("#popGuardSub");
        await page.waitFor('document.getElementById("popMoreMenu").hidden');
        page.assertZeroErrors("T2-05");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-2: Dashboard Nav & Module Boundaries ====================

    it("T2-06: Pressing Escape in #groupNameInput closes #groupComposerBox cleanly on #tab-devices", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await page.click("#newLightGroupBtn");
        await page.waitFor('!document.getElementById("groupComposerBox").hidden');
        await page.evaluate(`document.getElementById("groupNameInput").focus()`);
        await page.pressKey("Escape");
        await page.waitFor('document.getElementById("groupComposerBox").hidden');
        page.assertZeroErrors("T2-06");
      } finally {
        await page.close();
      }
    });

    it("T2-07: Query deep-link tabs (?tab=unknown, guard, auto_rules, proximity_adv, proximityAdv, display, devices_composer) route safely", async () => {
      for (const [qTab, expectedPanel, checkExpr] of [
        ["unknown_xyz", "tab-lighting", "true"],
        ["guard", "tab-devices", 'Boolean(document.getElementById("autoRulesSection"))'],
        ["auto_rules", "tab-devices", 'Boolean(document.getElementById("autoRulesSection"))'],
        ["proximity_adv", "tab-proximity", 'document.getElementById("bleDiagDetails").open === true'],
        ["proximityAdv", "tab-proximity", 'document.getElementById("bleDiagDetails").open === true'],
        ["display", "tab-devices", "true"],
        ["devices_composer", "tab-devices", '!document.getElementById("groupComposerBox").hidden'],
      ]) {
        const page = await openDashboard(browser, server, { queryTab: qTab });
        try {
          await page.waitFor(`document.getElementById(${JSON.stringify(expectedPanel)}).classList.contains("active")`);
          await page.waitFor(checkExpr, { label: `deep-link check for ${qTab}` });
          page.assertZeroErrors(`T2-07 ${qTab}`);
        } finally {
          await page.close();
        }
      }
    });

    it("T2-08: pending_dashboard_tab='auto_rules' switches to #tab-devices and sends clear_pending_tab", async () => {
      const page = await openDashboard(browser, server);
      try {
        await server.testClearLog();
        await server.testSetState({ pending_dashboard_tab: "auto_rules" });
        await page.evaluate(`window.__lbRefresh()`);
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        await sleep(80);
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.pending_dashboard_tab, null);
        const log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "clear_pending_tab"));
        page.assertZeroErrors("T2-08");
      } finally {
        await page.close();
      }
    });

    it("T2-09: Version buttons (#footVerBtn / #brandVerBtn) transition to #tab-settings and hide module sub-nav until segmented switch", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#footVerBtn");
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")', {
          timeoutMs: 4000,
        });
        const onSettings = await page.evaluate(`({
          mod: document.getElementById("appWindow").getAttribute("data-module"),
          allSubHidden: [...document.querySelectorAll(".nav-btn[data-module]")].every(b => b.hidden),
          noSegActive: [...document.querySelectorAll(".module-seg-btn")].every(b => !b.classList.contains("active")),
        })`);
        assert.equal(onSettings.mod, "settings");
        assert.equal(onSettings.allSubHidden, true);
        assert.equal(onSettings.noSegActive, true);

        await page.click('.module-seg-btn[data-module="guard"]');
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")', {
          timeoutMs: 4000,
        });
        assert.equal(
          await page.evaluate(`!document.getElementById("navBtnProximity").hidden && document.getElementById("navBtnLighting").hidden`),
          true,
        );
        page.assertZeroErrors("T2-09");
      } finally {
        await page.close();
      }
    });

    it("T2-10: QR login start/cancel toggles #qrFlowBox and renders non-broken #qrImage", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        await page.click("#qrStartBtn");
        await page.waitFor('!document.getElementById("qrFlowBox").hidden');
        await page.waitFor('!document.getElementById("qrImage").hidden');
        const imgOk = await page.evaluate(`(() => {
          const img = document.getElementById("qrImage");
          return img.complete && img.naturalWidth > 0;
        })()`);
        assert.equal(imgOk, true, "Expected #qrImage to load cleanly with naturalWidth > 0");

        await page.click("#qrCancelBtn");
        await page.waitFor('document.getElementById("qrFlowBox").hidden');
        page.assertZeroErrors("T2-10");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-3: Lighting & Display Boundaries ====================

    it(
      "T2-11 (M1): Rapid paired #lampMinRange -> #lampMaxRange drag does not leak dragging.* or stall updates",
      { skip: !INCLUDE_M1 },
      async () => {
        const page = await openDashboard(browser, server);
        try {
          await gotoTab(page, "devices");
          await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
          await ensureDetailsOpenFor(page, "#lampMinRange");

          await page.setRangeValue("#lampMinRange", 32, { commit: false });
          await sleep(30);
          await page.setRangeValue("#lampMaxRange", 82, { commit: true });
          await sleep(380);
          await page.waitFor('!window.LumiClient.isBusy()');

          const saved = await server.apiGet("/api/state");
          assert.equal(saved.data.min_brightness, 32);
          assert.equal(saved.data.max_brightness, 82);

          // Mutate backend out-of-band and trigger refresh -> UI MUST pick it up (no leaked dragging.*)
          await server.testSetState({ min_brightness: 28, max_brightness: 88 });
          await page.evaluate(`window.__lbRefresh()`);
          await page.waitFor('document.getElementById("lampMinRange").value === "28"');
          assert.equal(await page.evaluate(`document.getElementById("lampMaxRange").value`), "88");
          page.assertZeroErrors("T2-11");
        } finally {
          await page.close();
        }
      },
    );

    it(
      "T2-12 (M1): Rapid paired #dispMinRange -> #dispMaxRange drag does not leak dragging.* and preserves min < max",
      { skip: !INCLUDE_M1 },
      async () => {
        const page = await openDashboard(browser, server);
        try {
          await gotoTab(page, "devices");
          await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
          await ensureDetailsOpenFor(page, "#dispMinRange");

          await page.setRangeValue("#dispMinRange", 25, { commit: false });
          await sleep(30);
          await page.setRangeValue("#dispMaxRange", 85, { commit: true });
          await sleep(380);
          await page.waitFor('!window.LumiClient.isBusy()');

          const saved = await server.apiGet("/api/state");
          assert.equal(saved.data.display_min_brightness, 25);
          assert.equal(saved.data.display_max_brightness, 85);

          await server.testSetState({ display_min_brightness: 15, display_max_brightness: 95 });
          await page.evaluate(`window.__lbRefresh()`);
          await page.waitFor('document.getElementById("dispMinRange").value === "15"');
          assert.equal(await page.evaluate(`document.getElementById("dispMaxRange").value`), "95");
          page.assertZeroErrors("T2-12");
        } finally {
          await page.close();
        }
      },
    );

    it(
      "T2-13 (M1): Secondary sliders carry data-no-busy='true' so Client.post never disables them mid-drag",
      { skip: !INCLUDE_M1 },
      async () => {
        const page = await openDashboard(browser, server);
        try {
          const missing = await page.evaluate(`(() => {
            const ids = [
              "brightThresholdRange",
              "lampMinRange",
              "lampMaxRange",
              "dispMinRange",
              "dispMaxRange",
              "dispMaxLuxRange",
              "bleUnlockRssiRange",
              "bleLockRssiRange",
              "rhythmMorningCtRange",
              "rhythmMorningCapRange",
              "rhythmAfternoonCtRange",
              "rhythmAfternoonCapRange",
              "rhythmEveningCtRange",
              "rhythmEveningCapRange",
              "rhythmNightCtRange",
              "rhythmNightCapStartRange",
              "rhythmNightCapEndRange",
            ];
            return ids.filter(id => {
              const el = document.getElementById(id);
              return !el || el.getAttribute("data-no-busy") !== "true";
            });
          })()`);
          assert.deepEqual(missing, [], `Sliders missing data-no-busy="true": ${missing.join(", ")}`);
          page.assertZeroErrors("T2-13");
        } finally {
          await page.close();
        }
      },
    );

    it("T2-14: Extreme lux values (0, 1200, null) render cleanly without NaN in #lampCurveSvg or #displayCurveSvg", async () => {
      const page = await openDashboard(browser, server);
      try {
        for (const [lux, expectedLabel] of [
          [0, "0 lx"],
          [1200, "1200 lx"],
          [null, "—"],
        ]) {
          await gotoTab(page, "lighting");
          await server.testSetState({ ambient_lux: lux, raw_lux: lux });
          await page.evaluate(`window.__lbRefresh()`);
          await page.waitFor(
            `document.getElementById("heroLuxValue").textContent.trim() === ${JSON.stringify(expectedLabel)}`,
          );
          await gotoTab(page, "devices");
          await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
          await ensureDetailsOpenFor(page, "#lampCurveSvg");
          const hasNan = await page.evaluate(
            `document.getElementById("lampCurveSvg").innerHTML.includes("NaN") || document.getElementById("displayCurveSvg").innerHTML.includes("NaN")`,
          );
          assert.equal(hasNan, false, `Found NaN in #curveSection SVGs for lux=${lux}`);
        }
        page.assertZeroErrors("T2-14");
      } finally {
        await page.close();
      }
    });

    it("T2-15: Device with supports_brightness/color_temp/mode all false hides unsupported controls", async () => {
      await server.testSetState({
        supports_brightness: false,
        supports_color_temp: false,
        supports_mode: false,
      });
      const page = await openDashboard(browser, server);
      try {
        const snap = await page.evaluate(`({
          wrapsHidden: document.getElementById("lampControlsWrap").hidden,
          noDimHidden: document.getElementById("lampNoDimNote").hidden,
        })`);
        assert.equal(snap.wrapsHidden, true);
        assert.equal(snap.noDimHidden, false);
        page.assertZeroErrors("T2-15");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-4: Focus, Break & Rhythm Boundaries ====================

    it(
      "T2-16 (M1): #focusCustomMinInput clamps out-of-range (4->5, 241->240), ignores empty/sanitized non-numeric, and commits 5/240 via Enter",
      { skip: !INCLUDE_M1 },
      async () => {
        const page = await openDashboard(browser, server);
        try {
          await gotoTab(page, "rhythm");
          await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');

          // Out-of-range low: "4" -> clamped to 5 in both DOM and backend
          await page.setInputValue("#focusCustomMinInput", "4", {
            triggerChange: false,
            pressEnter: true,
          });
          await page.waitFor('!window.LumiClient.isBusy()');
          assert.equal(
            await page.evaluate(`document.getElementById("focusCustomMinInput").value`),
            "5",
          );
          let st = await server.apiGet("/api/state");
          assert.equal(st.data.focus_default_minutes, 5);

          // Out-of-range high: "241" -> clamped to 240 in both DOM and backend
          await page.setInputValue("#focusCustomMinInput", "241", {
            triggerChange: false,
            pressEnter: true,
          });
          await page.waitFor('!window.LumiClient.isBusy()');
          assert.equal(
            await page.evaluate(`document.getElementById("focusCustomMinInput").value`),
            "240",
          );
          st = await server.apiGet("/api/state");
          assert.equal(st.data.focus_default_minutes, 240);

          // Non-numeric ("abc" -> "" on <input type="number">) / empty restores previous custom value (240) without mutating backend
          for (const emptyOrSanitized of ["abc", ""]) {
            await page.setInputValue("#focusCustomMinInput", emptyOrSanitized, {
              triggerChange: true,
              pressEnter: true,
            });
            await sleep(60);
            assert.equal(
              await page.evaluate(`document.getElementById("focusCustomMinInput").value`),
              "240",
            );
            st = await server.apiGet("/api/state");
            assert.equal(st.data.focus_default_minutes, 240);
          }

          // Switch back to preset 45m, then commit exact bounds 5 and 240 via Enter
          await page.click('#focusPresetRow [data-focus-min="45"]');
          await page.waitFor('!window.LumiClient.isBusy()');
          st = await server.apiGet("/api/state");
          assert.equal(st.data.focus_default_minutes, 45);
          assert.equal(
            await page.evaluate(`document.getElementById("focusCustomMinInput").value`),
            "",
          );

          await page.setInputValue("#focusCustomMinInput", "5", {
            triggerChange: false,
            pressEnter: true,
          });
          await page.waitFor('!window.LumiClient.isBusy()');
          st = await server.apiGet("/api/state");
          assert.equal(st.data.focus_default_minutes, 5);
          assert.equal(
            await page.evaluate(`document.getElementById("focusCustomMinInput").value`),
            "5",
          );

          await page.setInputValue("#focusCustomMinInput", "240", {
            triggerChange: false,
            pressEnter: true,
          });
          await page.waitFor('!window.LumiClient.isBusy()');
          st = await server.apiGet("/api/state");
          assert.equal(st.data.focus_default_minutes, 240);
          assert.equal(
            await page.evaluate(`document.getElementById("focusCustomMinInput").value`),
            "240",
          );
          page.assertZeroErrors("T2-16");
        } finally {
          await page.close();
        }
      },
    );

    it(
      "T2-17 (M1): Custom focus_default_minutes=50 echoes in #focusCustomMinInput and syncs #popFocusPillBtn",
      { skip: !INCLUDE_M1 },
      async () => {
        await server.testSetState({ focus_default_minutes: 50 });
        const dash = await openDashboard(browser, server);
        try {
          await gotoTab(dash, "rhythm");
          await dash.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
          assert.equal(
            await dash.evaluate(`document.getElementById("focusCustomMinInput").value`),
            "50",
          );
          dash.assertZeroErrors("T2-17 dash");
        } finally {
          await dash.close();
        }

        const pop = await openPopover(browser, server);
        try {
          assert.equal(
            await pop.evaluate(`document.getElementById("popFocusLabel").textContent.trim()`),
            "专注 50m",
          );
          await pop.click("#popFocusPillBtn");
          await pop.waitFor('!document.getElementById("popFocusStopBtn").hidden');
          const st = await server.apiGet("/api/state");
          assert.equal(st.data.focus.state, "running");
          assert.equal(st.data.focus.total_seconds, 3000);
          pop.assertZeroErrors("T2-17 pop");
        } finally {
          await pop.close();
        }
      },
    );

    it(
      "T2-18 (M1): Rhythm <input type='time'> transient 'input' does not send /api/config or toast error; valid 'change' saves",
      { skip: !INCLUDE_M1 },
      async () => {
        const page = await openDashboard(browser, server);
        try {
          await gotoTab(page, "rhythm");
          await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
          await ensureDetailsOpenFor(page, "#rhythmMorningTime");

          // Incomplete time ("08:" coerced to "" by <input type="time">) & transient valid "09:30" via 'input' only:
          // neither triggers /api/config or an error toast because Rhythm commits on 'change' only.
          for (const transientVal of ["08:", "09:30"]) {
            await page.setInputValue("#rhythmMorningTime", transientVal, {
              triggerInput: true,
              triggerChange: false,
            });
            await sleep(250);
            assert.equal(
              await page.evaluate(`document.getElementById("toast").classList.contains("is-error")`),
              false,
            );
            const stTransient = await server.apiGet("/api/state");
            assert.equal(stTransient.data.rhythm_morning_start, "07:30");
          }

          await page.setInputValue("#rhythmMorningTime", "08:15", {
            triggerInput: false,
            triggerChange: true,
          });
          await sleep(250);
          await page.waitFor('!window.LumiClient.isBusy()');
          const st = await server.apiGet("/api/state");
          assert.equal(st.data.rhythm_morning_start, "08:15");
          page.assertZeroErrors("T2-18");
        } finally {
          await page.close();
        }
      },
    );

    it("T2-19: Invalid HH:MM pushed to /api/config returns error without crashing Dashboard", async () => {
      const page = await openDashboard(browser, server);
      try {
        const res = await page.evaluate(`(async () => {
          try {
            await window.LumiClient.post("/api/config", { rhythm_morning_start: "25:99" });
            return { ok: true };
          } catch (e) {
            return { ok: false, msg: e.message };
          }
        })()`);
        assert.equal(res.ok, false);
        assert.ok(res.msg.length > 0);
        await page.waitFor('document.getElementById("toast").classList.contains("show")');
        page.assertZeroErrors("T2-19");
      } finally {
        await page.close();
      }
    });

    it("T2-20: Clamshell closed shows #clamshellNote and handles null ambient_lux gracefully", async () => {
      await server.testSetState({ clamshell_closed: true, ambient_lux: null, raw_lux: null });
      const page = await openDashboard(browser, server);
      try {
        assert.equal(
          await page.evaluate(`!document.getElementById("clamshellNote").hidden`),
          true,
        );
        assert.equal(
          await page.evaluate(`document.getElementById("heroLuxValue").textContent.trim()`),
          "—",
        );
        page.assertZeroErrors("T2-20");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-5: BLE Proximity Boundaries ====================

    it("T2-21: ble_lock_rssi > ble_unlock_rssi is rejected by backend and clamped by UI sliders", async () => {
      const bad = await server.apiPost("/api/config", { ble_lock_rssi: -50, ble_unlock_rssi: -60 });
      assert.equal(bad.data.ok, false);

      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#bleLockRssiRange");

        // Drag lock RSSI above unlock RSSI (-60) -> UI pushes unlock RSSI up to match
        await page.setRangeValue("#bleLockRssiRange", -52, { commit: true });
        await sleep(350);
        await page.waitFor('!window.LumiClient.isBusy()');
        const st = await server.apiGet("/api/state");
        assert.ok(st.data.ble.lock_rssi <= st.data.ble.unlock_rssi);
        page.assertZeroErrors("T2-21");
      } finally {
        await page.close();
      }
    });

    it("T2-22: Empty BLE scan list renders gracefully and selecting empty UUID unbinds device", async () => {
      await server.testSetState({ ble: { discovered_devices: [] } });
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await page.click("#bleDeviceDropdownBtn");
        await page.waitFor('!document.getElementById("bleDeviceDropdownMenu").hidden');

        // Unbind button appears first because mock-ble-uuid-001 was bound
        await page.click("#bleDeviceDropdownMenu .ble-opt-btn");
        await page.waitFor('!window.LumiClient.isBusy()');
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.device_uuid, null);
        page.assertZeroErrors("T2-22");
      } finally {
        await page.close();
      }
    });

    it("T2-23: Escape closes #bleDeviceDropdownMenu (and arrow keys navigate under M1)", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await page.click("#bleDeviceDropdownBtn");
        await page.waitFor('!document.getElementById("bleDeviceDropdownMenu").hidden');

        if (INCLUDE_M1) {
          await page.pressKey("ArrowDown");
        }
        await page.pressKey("Escape");
        await page.waitFor('document.getElementById("bleDeviceDropdownMenu").hidden');
        page.assertZeroErrors("T2-23");
      } finally {
        await page.close();
      }
    });

    it("T2-24: ble_enabled=false or ble_paused=true mutes #bleActionRows and shows #blePausedTag", async () => {
      await server.testSetState({ ble_paused: true });
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        assert.equal(
          await page.evaluate(`document.getElementById("bleActionRows").classList.contains("is-muted")`),
          true,
        );
        assert.equal(
          await page.evaluate(`!document.getElementById("blePausedTag").hidden`),
          true,
        );
        page.assertZeroErrors("T2-24");
      } finally {
        await page.close();
      }
    });

    it("T2-25: BLE RSSI exact bounds (-95..-30) and delay/timeout chip boundaries persist cleanly", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#bleUnlockRssiRange");

        await page.setRangeValue("#bleLockRssiRange", -95, { commit: true });
        await sleep(340);
        await page.setRangeValue("#bleUnlockRssiRange", -30, { commit: true });
        await sleep(340);
        await page.click('#bleLockDelayChips [data-val="60"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(page, "#bleTimeoutChips");
        await page.click('#bleTimeoutChips [data-val="300"]');
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.lock_rssi, -95);
        assert.equal(st.data.ble.unlock_rssi, -30);
        assert.equal(st.data.ble.lock_delay, 60);
        assert.equal(st.data.ble.signal_timeout, 300);
        page.assertZeroErrors("T2-25");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-6: Group, Presence Popover & Auto-Update Boundaries ====================

    it("T2-26: Saving group with 0 devices selected shows group_all_members_none toast without corrupting state", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        await page.click("#newLightGroupBtn");
        await page.waitFor('!document.getElementById("groupComposerBox").hidden');
        await page.click("#groupClearAllBtn");
        // Uncheck primary inclusion checkbox inside composer if present
        await page.evaluate(`(() => {
          const primCb = document.querySelector('#groupComposerDevices input[type="checkbox"]');
          if (primCb && primCb.checked) primCb.click();
        })()`);
        await page.click("#groupSaveBtn");
        await page.waitFor('document.getElementById("toast").classList.contains("show")');
        const toastMsg = await page.evaluate(`document.getElementById("toast").textContent.trim()`);
        assert.equal(toastMsg, "尚未勾选联动灯具");

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.light_groups.length, 1);
        page.assertZeroErrors("T2-26");
      } finally {
        await page.close();
      }
    });

    it("T2-27: Partial group control failure shows non-fatal warning toast and updates UI", async () => {
      await server.testSetState({ group_partial_fail_next: true });
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await page.click(".light-group-card .light-group-controls button:nth-child(2)"); // All On
        await page.waitFor('document.getElementById("toast").classList.contains("show")');
        const msg = await page.evaluate(`document.getElementById("toast").textContent.trim()`);
        assert.match(msg, /1\/2/);
        page.assertZeroErrors("T2-27");
      } finally {
        await page.close();
      }
    });

    it("T2-28: Auto-update error & dev-mode (can_install=false) states prevent unsafe install and open settings from Popover", async () => {
      await server.testSetState({
        mock_latest_release: {
          error: "无法连接 GitHub，请检查网络",
          error_code: "network",
        },
      });
      const dash = await openDashboard(browser, server);
      try {
        await gotoTab(dash, "settings");
        await dash.waitFor('document.getElementById("tab-settings").classList.contains("active")');
        await dash.click("#updateActionBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');

        const errText = await dash.evaluate(`document.getElementById("aboutCard").textContent`);
        assert.ok(errText.includes("GitHub"), `Expected network error message in #aboutCard, got: ${errText}`);
        assert.equal(await dash.evaluate(`document.getElementById("updateActionBtn").disabled`), false);

        // Dev-mode: ready && !can_install -> refuses update_install API and keeps action safe
        await server.testSetState({
          update: {
            state: "ready",
            latest_version: "2.2.0",
            can_install: false,
            release_notes: "Dev mode check",
          },
        });
        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('!document.getElementById("updateNotesBox").hidden');
        const refuseRes = await server.apiPost("/api/action", { action: "update_install" });
        assert.equal(refuseRes.data.ok, false);
        assert.equal(refuseRes.data.error_code, "no_bundle");
        dash.assertZeroErrors("T2-28 dash");
      } finally {
        await dash.close();
      }

      const pop = await openPopover(browser, server);
      try {
        await server.testClearLog();
        await pop.waitFor('!document.getElementById("popUpdateBar").hidden');
        await pop.click("#popUpdateBtn");
        await sleep(80);
        const log = await server.testGetLog();
        assert.equal(log.some((e) => e.action === "update_install"), false);
        assert.ok(log.some((e) => e.action === "open_dashboard" && e.body?.tab === "settings"));
        pop.assertZeroErrors("T2-28 pop");
      } finally {
        await pop.close();
      }
    });

    it("T2-29: Auto-update downloading state shows #updateProgressWrap, disables #updateActionBtn, and shows #popUpdateBar", async () => {
      await server.testSetState({
        update: {
          state: "downloading",
          latest_version: "2.2.0",
          progress: 0.45,
          downloaded_bytes: 7077888,
          total_bytes: 15728640,
          can_install: false,
        },
      });
      const dash = await openDashboard(browser, server);
      try {
        await gotoTab(dash, "settings");
        await dash.waitFor('document.getElementById("tab-settings").classList.contains("active")');
        const dlSnap = await dash.evaluate(`({
          progressVisible: !document.getElementById("updateProgressWrap").hidden,
          btnDisabled: document.getElementById("updateActionBtn").disabled,
        })`);
        assert.equal(dlSnap.progressVisible, true);
        assert.equal(dlSnap.btnDisabled, true);

        await server.testSetState({
          update: {
            state: "ready",
            latest_version: "2.2.0",
            progress: 1.0,
            can_install: true,
          },
        });
        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('document.getElementById("updateProgressWrap").hidden');
        assert.equal(await dash.evaluate(`document.getElementById("updateActionBtn").disabled`), false);
        dash.assertZeroErrors("T2-29 dash");
      } finally {
        await dash.close();
      }
    });

    it("T2-30: Popover #popGuardCard renders away, paused, and off states cleanly without NaN or undefined", async () => {
      const page = await openPopover(browser, server);
      try {
        for (const patch of [
          { ble: { rssi: null, stage_presence: { nearby: false, status: "away", leaving_countdown: null } } },
          { ble_enabled: true, ble_paused: true },
          { ble_enabled: false, ble_paused: false },
        ]) {
          await server.testSetState(patch);
          await page.evaluate(`window.__lbRefresh()`);
          await sleep(60);
          const text = await page.evaluate(`document.getElementById("popGuardCard").textContent`);
          assert.equal(text.includes("NaN"), false);
          assert.equal(text.includes("undefined"), false);
        }
        page.assertZeroErrors("T2-30");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-7: Settings & Diagnostics Boundaries ====================

    it(
      "T2-31 (M1): Language set to en returns English-only backend error responses (zero CJK)",
      { skip: !INCLUDE_M1 },
      async () => {
        await server.testReset("english");
        const { data: badCfg } = await server.apiPost("/api/config", { focus_default_minutes: 999 });
        assert.equal(badCfg.ok, false);
        assert.equal(/[\u4e00-\u9fff]/.test(badCfg.error), false, `CJK leaked in en config error: ${badCfg.error}`);

        const { data: badInstall } = await server.apiPost("/api/action", {
          action: "update_install",
        });
        assert.equal(badInstall.ok, false);
        assert.equal(/[\u4e00-\u9fff]/.test(badInstall.error), false, `CJK leaked in en update error: ${badInstall.error}`);
      },
    );

    it("T2-32: ui_theme='auto' reacts dynamically to OS prefers-color-scheme changes", async () => {
      await server.testSetState({ ui_theme: "auto" });
      const page = await openDashboard(browser, server, { colorScheme: "light" });
      try {
        assert.equal(
          await page.evaluate(`document.documentElement.getAttribute("data-theme")`),
          "light",
        );
        await page.setColorScheme("dark");
        await page.waitFor('document.documentElement.getAttribute("data-theme") === "dark"');
        await page.setColorScheme("light");
        await page.waitFor('document.documentElement.getAttribute("data-theme") === "light"');
        page.assertZeroErrors("T2-32");
      } finally {
        await page.close();
      }
    });

    it("T2-33: LAN probe (#probeLanBtn inside #mijiaDiagMenu on #tab-devices) returns distinct localized toasts for online, rpc_unresponsive, and not_found", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#probeLanBtn");

        // 1. Online
        await page.click("#probeLanBtn");
        await page.waitFor('document.getElementById("toast").classList.contains("show")');
        const t1 = await page.evaluate(`document.getElementById("toast").textContent.trim()`);

        // 2. RPC unresponsive
        await server.testSetState({
          lan_scan_result_override: {
            ok: true,
            found: true,
            online: false,
            lan_rpc_unresponsive: true,
            lan_uptime_seconds: 7200,
          },
        });
        await page.click("#probeLanBtn");
        await sleep(80);
        const t2 = await page.evaluate(`document.getElementById("toast").textContent.trim()`);

        // 3. Not found
        await server.testSetState({
          lan_scan_result_override: {
            ok: true,
            found: false,
            online: false,
            lan_rpc_unresponsive: false,
            lan_uptime_seconds: null,
          },
        });
        await page.click("#probeLanBtn");
        await sleep(80);
        const t3 = await page.evaluate(`document.getElementById("toast").textContent.trim()`);

        assert.notEqual(t1, t2);
        assert.notEqual(t2, t3);
        assert.notEqual(t1, t3);
        page.assertZeroErrors("T2-33");
      } finally {
        await page.close();
      }
    });

    it("T2-34: #openLogBtn and #moreLogBtn carry data-no-busy='true' and stay unlocked", async () => {
      const dash = await openDashboard(browser, server);
      try {
        assert.equal(
          await dash.evaluate(`document.getElementById("openLogBtn").getAttribute("data-no-busy")`),
          "true",
        );
        await gotoTab(dash, "settings");
        await dash.click("#openLogBtn");
        assert.equal(await dash.evaluate(`window.LumiClient.isBusy()`), false);
        dash.assertZeroErrors("T2-34 dash");
      } finally {
        await dash.close();
      }

      const pop = await openPopover(browser, server);
      try {
        assert.equal(
          await pop.evaluate(`document.getElementById("moreLogBtn").getAttribute("data-no-busy")`),
          "true",
        );
        pop.assertZeroErrors("T2-34 pop");
      } finally {
        await pop.close();
      }
    });

    it("T2-35: Transient HTTP 500 on /api/state poll does not throw uncaught exceptions or wipe DOM", async () => {
      const page = await openDashboard(browser, server);
      try {
        const titleBefore = await page.evaluate(`document.getElementById("lampTitle").textContent.trim()`);
        await server.testSetState({ raise_next_request: true });
        await page.evaluate(`window.__lbRefresh()`);
        await sleep(120);
        const titleAfter = await page.evaluate(`document.getElementById("lampTitle").textContent.trim()`);
        assert.equal(titleAfter, titleBefore);
        // Clear expected intentional HTTP 500 from poll, assert 0 consoleErrors and 0 pageErrors
        assert.deepEqual(page.consoleErrors, []);
        assert.deepEqual(page.pageErrors, []);
      } finally {
        await page.close();
      }
    });

    // ==================== Tier 5 Regression Tests (T2-46..T2-54) ====================

    it("T2-46: Action buttons with Client.post() handle simulated HTTP 500 without uncaught pageErrors", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await server.testSetState({ raise_next_request: true });
        await page.click("#scanDisplayBtn");
        await sleep(150);

        await gotoTab(page, "settings");
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');
        await server.testSetState({ raise_next_request: true });
        await page.click("#openLogBtn");
        await sleep(100);

        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#bleOpenAxBtn");
        await server.testSetState({ raise_next_request: true });
        await page.click("#bleOpenAxBtn");
        await sleep(100);

        assert.deepEqual(page.pageErrors, []);
      } finally {
        await page.close();
      }
    });

    it("T2-47: Config slider & rhythm /api/config rejection reverts DOM controls and summaries to server state", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#brightThresholdRange");

        await server.testSetState({ raise_next_request: true });
        await page.setRangeValue("#brightThresholdRange", 240, { commit: true });
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await page.evaluate(`document.getElementById("brightThresholdRange").value`), "100");

        await server.testSetState({ raise_next_request: true });
        await page.setRangeValue("#lampMinRange", 42, { commit: true });
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await page.evaluate(`document.getElementById("lampMinRange").value`), "25");

        await server.testSetState({ raise_next_request: true });
        await page.setRangeValue("#dispMinRange", 40, { commit: true });
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await page.evaluate(`document.getElementById("dispMinRange").value`), "20");

        await server.testSetState({ raise_next_request: true });
        await page.setRangeValue("#dispMaxLuxRange", 700, { commit: true });
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await page.evaluate(`document.getElementById("dispMaxLuxRange").value`), "400");

        await gotoTab(page, "rhythm");
        await ensureDetailsOpenFor(page, "#rhythmMorningTime");
        await server.testSetState({ raise_next_request: true });
        await page.setInputValue("#rhythmMorningTime", "09:15", { triggerInput: false, triggerChange: true });
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await page.evaluate(`document.getElementById("rhythmMorningTime").value`), "07:30");

        await gotoTab(page, "proximity");
        await ensureDetailsOpenFor(page, "#bleUnlockRssiRange");
        await server.testSetState({ raise_next_request: true });
        await page.setRangeValue("#bleUnlockRssiRange", -45, { commit: true });
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await page.evaluate(`document.getElementById("bleUnlockRssiRange").value`), "-60");

        assert.deepEqual(page.pageErrors, []);
      } finally {
        await page.close();
      }
    });

    it("T2-48: Popover eye-break frosted strip (#popBreakStrip) and dual-BLE role switch (#moreBleRoleSwitchBtn) operate cleanly", async () => {
      await server.testSetState({
        break_enabled: true,
        break_reminder: { enabled: true, phase: "resting", rest_remaining_seconds: 25 },
        ble_backup_device_uuid: "mock-ble-uuid-002",
        ble_backup_device_name: "Apple Watch",
      });
      const pop = await openPopover(browser, server);
      try {
        // 1. Eye-break frosted strip inside amber card
        await pop.waitFor('!document.getElementById("popBreakStrip").hidden');
        const brkText = await pop.evaluate(`document.getElementById("popBreakText").textContent.trim()`);
        assert.ok(brkText.includes("25"), `Expected 25s in #popBreakText, got: ${brkText}`);
        await pop.click("#popBreakSnoozeBtn");
        await pop.waitFor('document.getElementById("popBreakStrip").hidden');

        // 2. Dual-BLE session role switch in #popMoreMenu updates #popGuardSub to Apple Watch
        await pop.click("#popMoreBtn");
        await pop.waitFor('!document.getElementById("popMoreMenu").hidden');
        assert.equal(
          await pop.evaluate(`!document.getElementById("moreBleRoleSwitchBtn").hidden`),
          true,
        );
        await pop.click("#moreBleRoleSwitchBtn");
        await pop.waitFor('!window.LumiClient.isBusy()');
        await pop.waitFor('document.getElementById("popGuardSub").textContent.includes("Apple Watch")');
        pop.assertZeroErrors("T2-48");
      } finally {
        await pop.close();
      }
    });

    it("T2-49: Open #bleDeviceDropdownMenu retains keyboard focus across background __lbRefresh() poll", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await page.evaluate(`document.getElementById("bleDeviceDropdownBtn").focus()`);
        await page.pressKey("ArrowDown");
        await page.waitFor('!document.getElementById("bleDeviceDropdownMenu").hidden');
        const beforeInMenu = await page.evaluate(`document.getElementById("bleDeviceDropdownMenu").contains(document.activeElement)`);
        assert.equal(beforeInMenu, true);

        await page.evaluate(`window.__lbRefresh()`);
        await sleep(120);
        const afterInMenu = await page.evaluate(`document.getElementById("bleDeviceDropdownMenu").contains(document.activeElement)`);
        assert.equal(afterInMenu, true);
        page.assertZeroErrors("T2-49");
      } finally {
        await page.close();
      }
    });

    it("T2-50: Rapid double-Enter in #groupNameInput creates only one light group", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await page.click("#newLightGroupBtn");
        await page.waitFor('!document.getElementById("groupComposerBox").hidden');

        await page.evaluate(`document.getElementById("groupNameInput").focus()`);
        await page.send("Input.insertText", { text: "DupGuardGroup" });
        await page.pressKey("Enter");
        await page.pressKey("Enter");
        await page.waitFor('document.getElementById("groupComposerBox").hidden');
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        const matches = st.data.light_groups.filter((g) => g.name === "DupGuardGroup");
        assert.equal(matches.length, 1);
        page.assertZeroErrors("T2-50");
      } finally {
        await page.close();
      }
    });

    it("T2-51: Keyboard Enter on #brandHomeBtn opens #moduleSplash split home screen", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.evaluate(`document.getElementById("brandHomeBtn").focus()`);
        await page.pressKey("Enter");
        await page.waitFor('!document.getElementById("moduleSplash").hidden');
        page.assertZeroErrors("T2-51");
      } finally {
        await page.close();
      }
    });

    it("T2-52: Typing in #focusCustomMinInput then directly clicking #focusStartBtn starts timer with typed minutes", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "rhythm");
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        await page.click("#focusCustomMinInput");
        await page.send("Input.insertText", { text: "50" });
        await page.click("#focusStartBtn");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.waitFor('document.getElementById("focusStartBtn").hidden');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.focus_default_minutes, 50);
        assert.equal(st.data.focus.state, "running");
        assert.equal(st.data.focus.total_seconds, 3000);
        page.assertZeroErrors("T2-52");
      } finally {
        await page.close();
      }
    });

    it("T2-53: Clicking #moreThemeBtn / #moreLangBtn in #popMoreMenu retains keyboard focus inside menu", async () => {
      const pop = await openPopover(browser, server);
      try {
        await pop.click("#popMoreBtn");
        await pop.waitFor('!document.getElementById("popMoreMenu").hidden');
        await pop.click("#moreThemeBtn");
        await pop.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await pop.evaluate(`document.activeElement?.id`), "moreThemeBtn");

        await pop.click("#moreLangBtn");
        await pop.waitFor('!window.LumiClient.isBusy()');
        assert.equal(await pop.evaluate(`document.activeElement?.id`), "moreLangBtn");
        pop.assertZeroErrors("T2-53");
      } finally {
        await pop.close();
      }
    });

    it("T2-54: Two-block Popover + ready #popUpdateBar + paused_away Focus + #popRestoreBtn stays unclipped at 304px & 328px in English", async () => {
      await server.testSetState({
        language: "en",
        manual_brightness_override: true,
        focus: { state: "paused_away", remaining_seconds: 900, total_seconds: 1500 },
        update: {
          state: "ready",
          latest_version: "2.2.0",
          can_install: true,
        },
      });
      for (const width of [328, 304]) {
        const pop = await openPopover(browser, server, {
          viewport: { width, height: 504, deviceScaleFactor: 2 },
        });
        try {
          const vis = await pop.evaluate(`({
            guardVisible: !document.getElementById("popGuardCard").hidden,
            updateVisible: !document.getElementById("popUpdateBar").hidden,
          })`);
          assert.equal(vis.guardVisible, true);
          assert.equal(vis.updateVisible, true);
          await assertNoHorizontalOverflow(pop, `T2-54 pop ${width}px`);
          await assertNoTextClipping(pop, `T2-54 pop ${width}px`);
          pop.assertZeroErrors(`T2-54 pop ${width}px`);
        } finally {
          await pop.close();
        }
      }
    });
  },
);
