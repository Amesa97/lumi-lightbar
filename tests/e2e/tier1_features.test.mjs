import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { MockUIServer } from "./server_harness.mjs";
import { CdpBrowser, checkChromeAvailability } from "./cdp_client.mjs";
import {
  VIEWPORTS,
  INCLUDE_M1,
  sleep,
  openDashboard,
  openPopover,
  ensureDetailsOpenFor,
  assertDragStripClearance,
} from "./helpers.mjs";

const chrome = checkChromeAvailability();

describe(
  "Tier 1: Feature Coverage (T1-01..T1-38; REQ-1..REQ-7)",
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

    // ==================== REQ-1: Popover Quick Controls ====================

    it("T1-01: Popover initial render shows lamp name, lux, 3 auto pills, sliders, and #footDashBtn", async () => {
      const page = await openPopover(browser, server);
      try {
        const snap = await page.evaluate(`({
          lampName: document.getElementById("popLampName").textContent.trim(),
          lux: document.getElementById("popLuxVal").textContent.trim(),
          autoPower: document.getElementById("popAutoPowerBtn").classList.contains("active"),
          autoAmb: document.getElementById("popAutoAmbientBtn").classList.contains("active"),
          autoRhy: document.getElementById("popAutoRhythmBtn").classList.contains("active"),
          brightVal: document.getElementById("popBrightVal").textContent.trim(),
          ctVal: document.getElementById("popCtVal").textContent.trim(),
          footVisible: !document.getElementById("footDashBtn").hidden,
        })`);
        assert.ok(snap.lampName.length > 0);
        assert.equal(snap.lux, "65 lx");
        assert.equal(snap.autoPower, true);
        assert.equal(snap.autoAmb, true);
        assert.equal(snap.autoRhy, false);
        assert.equal(snap.brightVal, "65%");
        assert.equal(snap.ctVal, "4200 K");
        assert.equal(snap.footVisible, true);
        page.assertZeroErrors("T1-01");
      } finally {
        await page.close();
      }
    });

    it("T1-02: Popover #popPowerBtn toggles /api/power, aria-pressed, and .is-lit card state", async () => {
      const page = await openPopover(browser, server);
      try {
        assert.equal(
          await page.evaluate(`document.getElementById("popLampCard").classList.contains("is-lit")`),
          true,
        );
        await page.click("#popPowerBtn");
        await page.waitFor(
          'document.getElementById("popPowerBtn").getAttribute("aria-pressed") === "false"',
          { label: "popPowerBtn off" },
        );
        const offState = await server.apiGet("/api/state");
        assert.equal(offState.data.last_known_power, false);
        assert.equal(
          await page.evaluate(`document.getElementById("popLampCard").classList.contains("is-lit")`),
          false,
        );

        await page.click("#popPowerBtn");
        await page.waitFor(
          'document.getElementById("popPowerBtn").getAttribute("aria-pressed") === "true"',
          { label: "popPowerBtn on" },
        );
        const onState = await server.apiGet("/api/state");
        assert.equal(onState.data.last_known_power, true);
        page.assertZeroErrors("T1-02");
      } finally {
        await page.close();
      }
    });

    it("T1-03: Popover #popBrightSlider and #popCtSlider post /api/brightness & /api/color_temp", async () => {
      const page = await openPopover(browser, server);
      try {
        await page.setRangeValue("#popBrightSlider", 48, { commit: true });
        await page.waitFor(
          'document.getElementById("popBrightVal").textContent.trim() === "48%"',
          { label: "popBrightVal 48%" },
        );
        await page.setRangeValue("#popCtSlider", 3600, { commit: true });
        await page.waitFor(
          'document.getElementById("popCtVal").textContent.trim() === "3600 K"',
          { label: "popCtVal 3600 K" },
        );
        await page.waitFor('!window.LumiClient.isBusy()', { label: "client idle" });

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.last_known_brightness, 48);
        assert.equal(st.data.last_known_color_temp, 3600);
        page.assertZeroErrors("T1-03");
      } finally {
        await page.close();
      }
    });

    it("T1-04: Popover scene presets highlight active scene and #popRestoreBtn clears override", async () => {
      const page = await openPopover(browser, server);
      try {
        await page.click("#popSceneWork");
        await page.waitFor(
          'document.getElementById("popSceneWork").classList.contains("active")',
          { label: "popSceneWork active" },
        );
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.active_scene, "work");
        assert.equal(st.data.last_known_brightness, 80);

        await page.click("#popSceneRest");
        await page.waitFor(
          'document.getElementById("popSceneRest").classList.contains("active")',
          { label: "popSceneRest active" },
        );

        await page.waitFor('!document.getElementById("popRestoreBtn").hidden', {
          label: "popRestoreBtn visible",
        });
        await page.click("#popRestoreBtn");
        await page.waitFor('document.getElementById("popRestoreBtn").hidden', {
          label: "popRestoreBtn hidden after restore",
        });
        st = await server.apiGet("/api/state");
        assert.equal(st.data.manual_brightness_override, false);
        assert.equal(st.data.active_scene, null);
        page.assertZeroErrors("T1-04");
      } finally {
        await page.close();
      }
    });

    it("T1-05: Popover 3 auto-lighting pills persist config changes", async () => {
      const page = await openPopover(browser, server);
      try {
        await page.click("#popAutoPowerBtn");
        await page.waitFor(
          'document.getElementById("popAutoPowerBtn").getAttribute("aria-pressed") === "false"',
          { label: "autoPower false" },
        );
        await page.click("#popAutoAmbientBtn");
        await page.waitFor(
          'document.getElementById("popAutoAmbientBtn").getAttribute("aria-pressed") === "false"',
          { label: "autoAmbient false" },
        );
        await page.click("#popAutoRhythmBtn");
        await page.waitFor(
          'document.getElementById("popAutoRhythmBtn").getAttribute("aria-pressed") === "true"',
          { label: "autoRhythm true" },
        );

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.auto_enabled, false);
        assert.equal(st.data.auto_brightness_enabled, false);
        assert.equal(st.data.rhythm_enabled, true);
        page.assertZeroErrors("T1-05");
      } finally {
        await page.close();
      }
    });

    it("T1-06: Popover #popMoreMenu opens, resizes, switches theme/lang, and triggers dashboard entries", async () => {
      const page = await openPopover(browser, server);
      try {
        await server.testClearLog();
        await page.click("#popMoreBtn");
        await page.waitFor('!document.getElementById("popMoreMenu").hidden', {
          label: "popMoreMenu open",
        });
        assert.equal(
          await page.evaluate(`document.getElementById("popMoreBtn").getAttribute("aria-expanded")`),
          "true",
        );

        // Switch theme light -> dark
        await page.click("#moreThemeBtn");
        await page.waitFor(
          'document.documentElement.getAttribute("data-theme") === "dark"',
          { label: "theme dark" },
        );

        // Switch language zh -> en
        await page.click("#moreLangBtn");
        await page.waitFor('document.documentElement.lang === "en"', { label: "lang en" });
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ui_theme, "dark");
        assert.equal(st.data.language, "en");
        assert.equal(st.data.resolved_language, "en");

        // Open auto rules -> sends open_dashboard("auto_rules")
        await page.click("#moreRulesBtn");
        await sleep(80);
        await page.click("#footDashBtn");
        await sleep(80);

        const log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "popover_resize"));
        assert.ok(
          log.some((e) => e.action === "open_dashboard" && e.body?.tab === "auto_rules"),
        );
        assert.ok(
          log.some((e) => e.action === "open_dashboard" && e.body?.tab === "lighting"),
        );
        page.assertZeroErrors("T1-06");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-2: Dashboard Nav & Drawer ====================

    it("T1-07: Dashboard all 5 sidebar tabs switch .tab-panel.active and aria-selected", async () => {
      const page = await openDashboard(browser, server);
      try {
        for (const tab of ["rhythm", "proximity", "devices", "settings", "lighting"]) {
          await page.click(`.nav-btn[data-tab="${tab}"]`);
          await page.waitFor(
            `document.getElementById("tab-${tab}").classList.contains("active")`,
            { label: `tab-${tab} active` },
          );
          const selected = await page.evaluate(
            `document.querySelector('.nav-btn[data-tab="${tab}"]').getAttribute("aria-selected")`,
          );
          assert.equal(selected, "true");
        }
        page.assertZeroErrors("T1-07");
      } finally {
        await page.close();
      }
    });

    it("T1-08: Dashboard .workspace top clearance clears drag strip without clipping header badges", async () => {
      const page = await openDashboard(browser, server);
      try {
        await assertDragStripClearance(page, "T1-08 lighting");
        const badgeRect = await page.evaluate(`(() => {
          const r = document.getElementById("heroLuxBadge").getBoundingClientRect();
          return { top: r.top, left: r.left, width: r.width, height: r.height };
        })()`);
        assert.ok(badgeRect.width > 0 && badgeRect.height > 0);
        page.assertZeroErrors("T1-08");
      } finally {
        await page.close();
      }
    });

    it("T1-09: #openAutoDrawerBtn opens #autoRulesDrawer, moves focus to #autoDrawerPanel, renders #lampCurveSvg", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('!document.getElementById("autoRulesDrawer").hidden', {
          label: "drawer open",
        });
        const snap = await page.evaluate(`({
          activeId: document.activeElement?.id,
          svgChildren: document.getElementById("lampCurveSvg")?.children.length || 0,
        })`);
        assert.equal(snap.activeId, "autoDrawerPanel");
        assert.ok(snap.svgChildren > 0, "Expected #lampCurveSvg to have rendered primitives");
        page.assertZeroErrors("T1-09");
      } finally {
        await page.close();
      }
    });

    it("T1-10: #closeAutoDrawerBtn and #autoDrawerBackdrop close #autoRulesDrawer and restore focus", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('!document.getElementById("autoRulesDrawer").hidden');
        await page.click("#closeAutoDrawerBtn");
        await page.waitFor('document.getElementById("autoRulesDrawer").hidden');
        assert.equal(
          await page.evaluate(`document.activeElement?.id`),
          "openAutoDrawerBtn",
        );

        await page.click("#openAutoDrawerBtn");
        await page.waitFor('!document.getElementById("autoRulesDrawer").hidden');
        // Click left edge over backdrop (outside 440px right-aligned panel)
        await page.clickAt(50, 300);
        await page.waitFor('document.getElementById("autoRulesDrawer").hidden');
        assert.equal(
          await page.evaluate(`document.activeElement?.id`),
          "openAutoDrawerBtn",
        );
        page.assertZeroErrors("T1-10");
      } finally {
        await page.close();
      }
    });

    it("T1-11: Tab and Shift+Tab focus wrap stays trapped inside #autoRulesDrawer while open", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('!document.getElementById("autoRulesDrawer").hidden');
        await ensureDetailsOpenFor(page, "#remoteGuardSwitch");

        // Focus last focusable element and press Tab -> wraps to first inside panel
        const firstLast = await page.evaluate(`(() => {
          const panel = document.getElementById("autoDrawerPanel");
          const els = [...panel.querySelectorAll('button:not([disabled]), input:not([disabled]), summary, [tabindex]:not([tabindex="-1"])')]
            .filter(el => el.offsetParent !== null);
          els[0].setAttribute("data-e2e-pos", "first");
          els[els.length - 1].setAttribute("data-e2e-pos", "last");
          els[els.length - 1].focus();
          return { firstId: els[0].id, lastId: els[els.length - 1].id };
        })()`);
        await page.pressKey("Tab");
        assert.equal(
          await page.evaluate(`document.activeElement?.getAttribute("data-e2e-pos")`),
          "first",
        );

        await page.pressKey("Tab", { shift: true });
        assert.equal(
          await page.evaluate(`document.activeElement?.getAttribute("data-e2e-pos")`),
          "last",
        );
        page.assertZeroErrors("T1-11");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-3: Lighting Curves, Sliders & Display ====================

    it("T1-12: Dashboard #lampPowerBtn, sliders (pointer drag + value), scenes, and #lampModeGrid update state", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.dragRangeToRatio("#lampBrightSlider", 0.3);
        await page.waitFor('!window.LumiClient.isBusy()');
        const draggedVal = Number(
          await page.evaluate(`document.getElementById("lampBrightSlider").value`),
        );
        assert.ok(draggedVal >= 1 && draggedVal < 55, `Expected dragged brightness < 55, got ${draggedVal}`);
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.last_known_brightness, draggedVal);

        await page.setRangeValue("#lampBrightSlider", 72, { commit: true });
        await page.setRangeValue("#lampCtSlider", 4800, { commit: true });
        await page.waitFor('!window.LumiClient.isBusy()');

        st = await server.apiGet("/api/state");
        assert.equal(st.data.last_known_brightness, 72);
        assert.equal(st.data.last_known_color_temp, 4800);

        await page.click("#sceneDailyBtn");
        await page.waitFor('document.getElementById("sceneDailyBtn").classList.contains("active")');

        await ensureDetailsOpenFor(page, "#lampModeGrid");
        await page.click('#lampModeGrid [data-mode="2"], #lampModeGrid button:nth-child(2)');
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.last_known_mode, 2);

        await page.click("#lampPowerBtn");
        await page.waitFor(
          'document.getElementById("lampPowerBtn").getAttribute("aria-pressed") === "false"',
        );
        st = await server.apiGet("/api/state");
        assert.equal(st.data.last_known_power, false);
        page.assertZeroErrors("T1-12");
      } finally {
        await page.close();
      }
    });

    it("T1-13: External display card & Devices section update /api/display_brightness", async () => {
      const page = await openDashboard(browser, server);
      try {
        const homeVisible = await page.evaluate(
          `!document.getElementById("homeDisplayCard").hidden && document.getElementById("homeDisplayCard").textContent.includes("Studio Display")`,
        );
        assert.equal(homeVisible, true);

        await page.setRangeValue("#homeDisplayBrightSlider", 44, { commit: true });
        await page.waitFor(
          'document.getElementById("homeDisplayBrightVal").textContent.trim() === "44%"',
        );
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.last_display_brightness, 44);
        assert.equal(st.data.manual_display_brightness_override, true);
        page.assertZeroErrors("T1-13");
      } finally {
        await page.close();
      }
    });

    it("T1-14: #homeDisplayRestoreBtn and #displayRestoreBtn appear on manual override and restore auto dimming", async () => {
      await server.testSetState({ manual_display_brightness_override: true, last_display_brightness: 85 });
      const page = await openDashboard(browser, server);
      try {
        await page.waitFor('!document.getElementById("homeDisplayRestoreBtn").hidden');
        await page.click("#homeDisplayRestoreBtn");
        await page.waitFor('document.getElementById("homeDisplayRestoreBtn").hidden');
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.manual_display_brightness_override, false);
        page.assertZeroErrors("T1-14");
      } finally {
        await page.close();
      }
    });

    it("T1-15: #alsGateSwitch toggles threshold controls; lux preset chips & #useCurrentLuxBtn save bright_lux_threshold", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('!document.getElementById("autoRulesDrawer").hidden');

        await page.click("#alsGateSwitch");
        await page.waitFor('!document.getElementById("alsThresholdControls").hidden');
        await page.waitFor('!window.LumiClient.isBusy()');

        await page.click('#luxPresetChips [data-lux="180"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.als_gate_enabled, true);
        assert.equal(st.data.bright_lux_threshold, 180);

        await page.click("#useCurrentLuxBtn");
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.bright_lux_threshold, 65);
        page.assertZeroErrors("T1-15");
      } finally {
        await page.close();
      }
    });

    it("T1-16: #lampMinRange and #lampMaxRange update #lampCurveSvg and persist min/max brightness", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('!document.getElementById("autoRulesDrawer").hidden');

        const svgBefore = await page.evaluate(`document.getElementById("lampCurveSvg").innerHTML`);
        await page.setRangeValue("#lampMinRange", 35, { commit: true });
        await sleep(320);
        await page.setRangeValue("#lampMaxRange", 78, { commit: true });
        await sleep(320);
        await page.waitFor('!window.LumiClient.isBusy()');

        const svgAfter = await page.evaluate(`document.getElementById("lampCurveSvg").innerHTML`);
        assert.notEqual(svgAfter, svgBefore);

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.min_brightness, 35);
        assert.equal(st.data.max_brightness, 78);
        page.assertZeroErrors("T1-16");
      } finally {
        await page.close();
      }
    });

    it("T1-17: Display curve <details> sliders (#dispMinRange/#dispMaxRange/#dispMaxLuxRange) update #displayCurveSvg", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="devices"]');
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#dispMinRange");

        const svgBefore = await page.evaluate(`document.getElementById("displayCurveSvg").innerHTML`);
        await page.setRangeValue("#dispMinRange", 30, { commit: true });
        await sleep(340);
        await page.setRangeValue("#dispMaxRange", 82, { commit: true });
        await sleep(340);
        await page.setRangeValue("#dispMaxLuxRange", 600, { commit: true });
        await sleep(340);
        await page.waitFor('!window.LumiClient.isBusy()');

        const svgAfter = await page.evaluate(`document.getElementById("displayCurveSvg").innerHTML`);
        assert.notEqual(svgAfter, svgBefore);
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.display_min_brightness, 30);
        assert.equal(st.data.display_max_brightness, 82);
        assert.equal(st.data.display_max_lux, 600);
        page.assertZeroErrors("T1-17");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-4: Focus, Break & Rhythm ====================

    it("T1-18: Focus preset selection + start -> pause -> resume -> stop lifecycle", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="rhythm"]');
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');

        await page.click('#focusPresetRow [data-focus-min="45"]');
        await page.waitFor('!window.LumiClient.isBusy()');

        await page.click("#focusStartBtn");
        await page.waitFor('!document.getElementById("focusPauseBtn").hidden');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "running");
        assert.equal(st.data.focus.total_seconds, 45 * 60);

        await page.click("#focusPauseBtn");
        await page.waitFor('!document.getElementById("focusResumeBtn").hidden');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "paused_manual");

        await page.click("#focusResumeBtn");
        await page.waitFor('!document.getElementById("focusPauseBtn").hidden');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "running");

        await page.click("#focusStopBtn");
        await page.waitFor('!document.getElementById("focusStartBtn").hidden');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "idle");
        page.assertZeroErrors("T1-18");
      } finally {
        await page.close();
      }
    });

    it("T1-19: Focus switches (#focusLightSwitch, #focusAutoRestSwitch, #focusAutoCycleSwitch) & CT/rest chips persist", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="rhythm"]');
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');

        await ensureDetailsOpenFor(page, "#focusLightSwitch");
        await page.click("#focusLightSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(page, "#focusCtChips");
        await page.click('#focusCtChips [data-focus-ct="5500"]');
        await page.waitFor('!window.LumiClient.isBusy()');

        // Pick rest duration while focus_auto_rest is enabled (M1 hides #focusRestChips when disabled)
        await ensureDetailsOpenFor(page, "#focusRestChips");
        await page.click('#focusRestChips [data-focus-rest="10"]');
        await page.waitFor('!window.LumiClient.isBusy()');

        await page.click("#focusAutoRestSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#focusAutoCycleSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.focus_light_enabled, true);
        assert.equal(st.data.focus_target_ct, 5500);
        assert.equal(st.data.focus_auto_rest, false);
        assert.equal(st.data.focus_auto_cycle, false);
        assert.equal(st.data.focus_rest_minutes, 10);
        page.assertZeroErrors("T1-19");
      } finally {
        await page.close();
      }
    });

    it("T1-20: Break enable, interval/duration/reset chips & #breakResetBtn reset break meter", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="rhythm"]');
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');

        await page.click("#breakEnabledSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#breakIntervalChips [data-break-int="30"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(page, "#breakDurationChips");
        await page.click('#breakDurationChips [data-break-dur="30"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(page, "#breakNaturalResetChips");
        await page.click('#breakNaturalResetChips [data-break-rst="5"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(page, "#breakDaytimeGlowSwitch");
        await page.click("#breakDaytimeGlowSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');

        await server.testSetState({ break_reminder: { accumulated_seconds: 600 } });
        await page.click("#breakResetBtn");
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.break_enabled, true);
        assert.equal(st.data.break_interval_minutes, 30);
        assert.equal(st.data.break_duration_seconds, 30);
        assert.equal(st.data.break_natural_reset_minutes, 5);
        assert.equal(st.data.cue_daytime_glow_enabled, false);
        assert.equal(st.data.break_reminder.accumulated_seconds, 0);
        page.assertZeroErrors("T1-20");
      } finally {
        await page.close();
      }
    });

    it("T1-21: Enabling #rhythmEnabledSwitch renders #rhythmCurveSvg and shows #lampRhythmBadge", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="rhythm"]');
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        await page.click("#rhythmEnabledSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');

        const curveCount = await page.evaluate(
          `document.getElementById("rhythmCurveSvg")?.children.length || 0`,
        );
        assert.ok(curveCount > 0);

        await page.click('.nav-btn[data-tab="lighting"]');
        await page.waitFor('!document.getElementById("lampRhythmBadge").hidden');
        page.assertZeroErrors("T1-21");
      } finally {
        await page.close();
      }
    });

    it("T1-22: Rhythm stage CT/cap sliders update config and #rhythmRestoreBtn clears manual grace", async () => {
      await server.testSetState({ rhythm_enabled: true, rhythm: { manual_grace: true } });
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="rhythm"]');
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#rhythmMorningCtRange");

        await page.waitFor('!document.getElementById("rhythmRestoreBtn").hidden');
        await page.click("#rhythmRestoreBtn");
        await page.waitFor('document.getElementById("rhythmRestoreBtn").hidden');

        await page.setRangeValue("#rhythmMorningCtRange", 5200, { commit: true });
        await sleep(380);
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.rhythm.manual_grace, false);
        assert.equal(st.data.rhythm_morning_ct, 5200);
        page.assertZeroErrors("T1-22");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-5: BLE Proximity ====================

    it("T1-23: Entering proximity tab triggers ble_scan_start and leaving triggers ble_scan_stop", async () => {
      const page = await openDashboard(browser, server);
      try {
        await server.testClearLog();
        await page.click('.nav-btn[data-tab="proximity"]');
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await sleep(80);
        let log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "ble_scan_start"));

        await page.click('.nav-btn[data-tab="lighting"]');
        await page.waitFor('document.getElementById("tab-lighting").classList.contains("active")');
        await sleep(80);
        log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "ble_scan_stop"));
        page.assertZeroErrors("T1-23");
      } finally {
        await page.close();
      }
    });

    it("T1-24: #bleDeviceDropdown selects discovered BLE device and syncs #bleSelectedName & #bleDeviceSelect", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="proximity"]');
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');

        await page.click("#bleDeviceDropdownBtn");
        await page.waitFor('!document.getElementById("bleDeviceDropdownMenu").hidden');
        await page.clickByText("#bleDeviceDropdownMenu", ".ble-opt-btn", "Apple Watch");
        await page.waitFor(
          'document.getElementById("bleSelectedName").textContent.includes("Apple Watch")',
        );

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.device_uuid, "mock-ble-uuid-002");
        assert.equal(
          await page.evaluate(`document.getElementById("bleDeviceSelect").value`),
          "mock-ble-uuid-002",
        );
        page.assertZeroErrors("T1-24");
      } finally {
        await page.close();
      }
    });

    it("T1-25: Proximity action switches persist ble_enabled, wake, auto_unlock, auto_lock, light_sync", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="proximity"]');
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');

        for (const id of [
          "#bleWakeSwitch",
          "#bleAutoUnlockSwitch",
          "#bleAutoLockSwitch",
          "#bleLightSyncSwitch",
          "#bleEnabledSwitch",
        ]) {
          await page.click(id);
          await page.waitFor('!window.LumiClient.isBusy()');
        }

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.wake_on_proximity, false);
        assert.equal(st.data.ble.auto_unlock_enabled, false);
        assert.equal(st.data.ble.auto_lock_enabled, false);
        assert.equal(st.data.ble.light_sync_enabled, false);
        assert.equal(st.data.ble.enabled, false);
        page.assertZeroErrors("T1-25");
      } finally {
        await page.close();
      }
    });

    it("T1-26: Proximity lock/password/accessibility/privacy buttons invoke expected actions", async () => {
      await server.testSetState({ ble: { accessibility_trusted: false } });
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="proximity"]');
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await server.testClearLog();

        for (const sel of [
          "#bleLockNowBtn",
          "#bleClearPwBtn",
          "#bleSetPwBtn",
          "#bleReqAxBtn",
          "#bleOpenAxBtn",
          "#bleOpenBtBtn",
        ]) {
          await page.click(sel);
          await page.waitFor('!window.LumiClient.isBusy()');
        }
        await sleep(100);

        const log = await server.testGetLog();
        for (const act of [
          "ble_lock_now",
          "ble_clear_password",
          "ble_prompt_password",
          "ble_request_accessibility",
        ]) {
          assert.ok(log.some((e) => e.action === act), `Missing action ${act}`);
        }
        assert.ok(
          log.some((e) => e.action === "ble_open_privacy" && e.body?.pane === "accessibility"),
        );
        assert.ok(
          log.some((e) => e.action === "ble_open_privacy" && e.body?.pane === "bluetooth"),
        );
        page.assertZeroErrors("T1-26");
      } finally {
        await page.close();
      }
    });

    it("T1-27: #bleAdvancedDetails renders 4-stage diagnostics, RSSI sliders, chips, and #bleScriptRow toggle", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="proximity"]');
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#bleStage1");

        const stagesOk = await page.evaluate(`
          ["bleStage1","bleStage2","bleStage3"].every(id => document.getElementById(id).classList.contains("ok")) &&
          document.getElementById("bleStage4Val").textContent.includes("09:10:00")
        `);
        assert.equal(stagesOk, true);

        await page.setRangeValue("#bleUnlockRssiRange", -58, { commit: true });
        await sleep(340);
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#bleLockDelayChips [data-val="15"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#bleTimeoutChips [data-val="120"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#bleScanMinChips [data-val="-80"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#bleEventScriptSwitch");
        await page.waitFor('!document.getElementById("bleScriptRow").hidden');
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.unlock_rssi, -58);
        assert.equal(st.data.ble.lock_delay, 15);
        assert.equal(st.data.ble.signal_timeout, 120);
        assert.equal(st.data.ble.scan_min_rssi, -80);
        assert.equal(st.data.ble.run_event_script, true);
        page.assertZeroErrors("T1-27");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-6: Mijia Picker, Light Groups & Wireless ====================

    it("T1-28: #primaryPickerList selects primary light and updates state", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="devices"]');
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        // Click second picker item (mock_lamp_2)
        await page.click("#primaryPickerList .picker-item:nth-child(2)");
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.did, "mock_lamp_2");
        assert.equal(
          await page.evaluate(`document.getElementById("lampTitle").textContent.trim()`),
          "米家台灯 1S",
        );
        page.assertZeroErrors("T1-28");
      } finally {
        await page.close();
      }
    });

    it("T1-29: Group composer creates a new multi-light group with preset name and selected devices", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="devices"]');
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        await page.click("#newLightGroupBtn");
        await page.waitFor('!document.getElementById("groupComposerBox").hidden');
        await page.click('#groupNamePresets [data-preset-key="group_preset_desk"]');
        await page.click("#groupSelectAllBtn");
        await page.click("#groupSaveBtn");
        await page.waitFor('document.getElementById("groupComposerBox").hidden');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.light_groups.length, 2);
        page.assertZeroErrors("T1-29");
      } finally {
        await page.close();
      }
    });

    it("T1-30: Existing light group supports edit, sync toggle, power control, and delete", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="devices"]');
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        // Edit first group name
        await page.click(".light-group-card .light-group-controls button:nth-child(4)");
        await page.waitFor('!document.getElementById("groupComposerBox").hidden');
        await page.setInputValue("#groupNameInput", "主工作台灯组", { pressEnter: false });
        await page.click("#groupSaveBtn");
        await page.waitFor('document.getElementById("groupComposerBox").hidden');

        let st = await server.apiGet("/api/state");
        assert.equal(st.data.light_groups[0].name, "主工作台灯组");

        // Toggle sync off, control off, then delete
        await page.click(".light-group-card .inline-switch-label");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click(".light-group-card .light-group-controls button:nth-child(3)"); // All Off
        await page.waitFor('!window.LumiClient.isBusy()');

        st = await server.apiGet("/api/state");
        assert.equal(st.data.light_groups[0].sync_with_primary, false);
        assert.equal(st.data.last_group_power, false);

        await page.click(".light-group-card .danger-text");
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.light_groups.length, 0);
        page.assertZeroErrors("T1-30");
      } finally {
        await page.close();
      }
    });

    it("T1-31: Legacy group_devices fallback controls grp_default in Popover (and Dashboard under M1)", async () => {
      await server.testReset("legacy_group");
      const pop = await openPopover(browser, server);
      try {
        await pop.waitFor('!document.getElementById("popGroupBar").hidden');
        await server.testClearLog();
        await pop.click("#popGroupBar .pop-group-row button:first-of-type");
        await pop.waitFor('!window.LumiClient.isBusy()');

        const log = await server.testGetLog();
        assert.ok(
          log.some((e) => e.action === "group_power" && e.body?.group_id === "grp_default"),
          "Expected Popover /api/group_power call with group_id=grp_default",
        );
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.last_group_power, true);
        assert.equal(st.data.last_group_id, "grp_default");
        assert.equal(st.data.last_group_include_primary, true);
        pop.assertZeroErrors("T1-31 popover");
      } finally {
        await pop.close();
      }

      if (INCLUDE_M1) {
        const dash = await openDashboard(browser, server);
        try {
          await dash.click('.nav-btn[data-tab="devices"]');
          await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');
          const hasPrimaryPill = await dash.evaluate(
            `Boolean(document.querySelector(".light-group-card .group-member-pill.is-primary"))`,
          );
          assert.equal(hasPrimaryPill, true, "Expected grp_default to render primary lamp pill (include_primary=true)");
          await server.testClearLog();
          await dash.click(".light-group-card .light-group-controls button:nth-child(3)");
          await dash.waitFor('!window.LumiClient.isBusy()');
          const log = await server.testGetLog();
          assert.ok(
            log.some((e) => e.action === "control_light_group" && e.body?.group_id === "grp_default"),
            "Expected Dashboard legacy group fallback to use grp_default",
          );
          const dashSt = await server.apiGet("/api/state");
          assert.equal(dashSt.data.last_group_id, "grp_default");
          assert.equal(dashSt.data.last_group_include_primary, true);
          dash.assertZeroErrors("T1-31 dashboard");
        } finally {
          await dash.close();
        }
      }
    });

    it("T1-32: Wireless section renders battery pills and audio connect/disconnect controls in Dashboard & Popover", async () => {
      const pop = await openPopover(browser, server);
      try {
        const popText = await pop.evaluate(`document.getElementById("popWirelessList").textContent`);
        assert.ok(popText.includes("AirPods Pro"));
        assert.ok(popText.includes("88%"));
        assert.ok(popText.includes("15%"));

        // Disconnect default audio output
        await pop.click("#popWirelessList .pop-w-row .pop-mini-btn");
        await pop.waitFor('!window.LumiClient.isBusy()');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.wireless.devices[0].audio_connected, false);
        assert.equal(st.data.wireless.devices[0].is_default_output, false);
        pop.assertZeroErrors("T1-32 popover");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server);
      try {
        await dash.click('.nav-btn[data-tab="devices"]');
        await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        // Reconnect from Dashboard
        await dash.click("#wirelessActiveList .w-card .chip-btn");
        await dash.waitFor('!window.LumiClient.isBusy()');
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.wireless.devices[0].is_default_output, true);
        dash.assertZeroErrors("T1-32 dashboard");
      } finally {
        await dash.close();
      }
    });

    it("T1-33: Wireless <details> settings toggle HUD, low battery, preview HUD, threshold & poll chips", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="devices"]');
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#wirelessHudSwitch");
        await server.testClearLog();

        await page.click("#wirelessHudSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#wirelessLowBattSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#wirelessHudPreviewBtn");
        await page.click('#wirelessThreshChips [data-w-thresh="25"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#wirelessPollChips [data-w-poll="10"]');
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.wireless_hud_enabled, false);
        assert.equal(st.data.wireless_low_battery_enabled, false);
        assert.equal(st.data.wireless_low_battery_threshold, 25);
        assert.equal(st.data.wireless_poll_minutes, 10);

        const log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "wireless_preview_hud"));
        page.assertZeroErrors("T1-33");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-7: Settings & Diagnostics ====================

    it("T1-34: #langSeg switches language (auto -> zh -> en) updating [data-i18n] and document.documentElement.lang", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="settings"]');
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');

        await page.click('#langSeg [data-lang="en"]');
        await page.waitFor('document.documentElement.lang === "en"');
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(
          await page.evaluate(`document.querySelector('#tab-settings h1').textContent.trim()`),
          "Settings",
        );
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.language, "en");
        assert.equal(st.data.resolved_language, "en");

        await page.click('#langSeg [data-lang="zh"]');
        await page.waitFor('document.documentElement.lang === "zh-CN"');
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(
          await page.evaluate(`document.querySelector('#tab-settings h1').textContent.trim()`),
          "偏好设置",
        );
        st = await server.apiGet("/api/state");
        assert.equal(st.data.language, "zh");
        assert.equal(st.data.resolved_language, "zh");
        page.assertZeroErrors("T1-34");
      } finally {
        await page.close();
      }
    });

    it("T1-35: #themeSeg switches theme (auto -> light -> dark) updating html[data-theme]", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="settings"]');
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');

        await page.click('#themeSeg [data-theme="dark"]');
        await page.waitFor('document.documentElement.getAttribute("data-theme") === "dark"');
        await page.waitFor('!window.LumiClient.isBusy()');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.ui_theme, "dark");

        await page.click('#themeSeg [data-theme="light"]');
        await page.waitFor('document.documentElement.getAttribute("data-theme") === "light"');
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.ui_theme, "light");
        page.assertZeroErrors("T1-35");
      } finally {
        await page.close();
      }
    });

    it("T1-36: Settings toggles #menubarMinBattSwitch, #settingsFocusMenubarSwitch, and renders 4 #systemStatusPills", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="settings"]');
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');

        assert.equal(
          await page.evaluate(`document.querySelectorAll("#systemStatusPills .meta-tag").length`),
          4,
        );

        await page.click("#menubarMinBattSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#settingsFocusMenubarSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.menubar_show_min_battery, true);
        assert.equal(st.data.menubar_show_focus_timer, true);
        page.assertZeroErrors("T1-36");
      } finally {
        await page.close();
      }
    });

    it(
      "T1-37 (M1): Open-at-Login toggle in #tab-settings reflects open_at_login and invokes toggle_login_item/set_login_item",
      { skip: !INCLUDE_M1 },
      async () => {
        const page = await openDashboard(browser, server);
        try {
          await page.click('.nav-btn[data-tab="settings"]');
          await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');
          await server.testClearLog();

          // Locate Open-at-Login checkbox inside #tab-settings beyond the two existing ones
          const selector = await page.evaluate(`(() => {
            const cbs = [...document.querySelectorAll('#tab-settings input[type="checkbox"]')];
            const extra = cbs.find(el => el.id !== "menubarMinBattSwitch" && el.id !== "settingsFocusMenubarSwitch");
            return extra && extra.id ? "#" + extra.id : null;
          })()`);
          assert.ok(selector, "Expected Open-at-Login checkbox in #tab-settings");

          await page.click(selector);
          await page.waitFor('!window.LumiClient.isBusy()');
          const st = await server.apiGet("/api/state");
          assert.equal(st.data.open_at_login, true);
          const log = await server.testGetLog();
          assert.ok(
            log.some((e) => e.action === "toggle_login_item" || e.action === "set_login_item"),
          );
          page.assertZeroErrors("T1-37");
        } finally {
          await page.close();
        }
      },
    );

    it("T1-38: Diagnostics buttons (#probeLanBtn, #syncActionBtn, #openLogBtn, #quitAppBtn) invoke expected actions", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="settings"]');
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');
        await server.testClearLog();

        await page.click("#probeLanBtn");
        await page.waitFor('document.getElementById("toast").classList.contains("show")');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#syncActionBtn");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#openLogBtn");
        await page.click("#quitAppBtn");
        await page.waitFor('!window.LumiClient.isBusy()');
        await sleep(120);

        const log = await server.testGetLog();
        for (const act of ["lan_scan", "sync_state", "open_log", "quit_app"]) {
          assert.ok(log.some((e) => e.action === act), `Missing action ${act}`);
        }
        page.assertZeroErrors("T1-38");
      } finally {
        await page.close();
      }
    });
  },
);
