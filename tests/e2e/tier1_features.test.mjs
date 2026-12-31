import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { MockUIServer } from "./server_harness.mjs";
import { CdpBrowser, checkChromeAvailability } from "./cdp_client.mjs";
import {
  VIEWPORTS,
  DASHBOARD_TABS,
  SECONDARY_MENU_IDS,
  PRUNED_UI_IDS,
  INCLUDE_M1,
  sleep,
  openDashboard,
  openPopover,
  ensureDetailsOpenFor,
  assertDragStripClearance,
  gotoTab,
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

    it("T1-01: Popover initial render shows two solid gradient cards, power badge, sliders, and 4 quick pills", async () => {
      const page = await openPopover(browser, server);
      try {
        const snap = await page.evaluate(`({
          glowTitle: document.getElementById("popGlowOpenBtn").textContent.trim(),
          glowTooltip: document.getElementById("popGlowOpenBtn").getAttribute("title") || "",
          powerLabel: document.getElementById("popPowerLabel").textContent.trim(),
          powerPressed: document.getElementById("popPowerBtn").getAttribute("aria-pressed"),
          autoPower: document.getElementById("popAutoPowerBtn").classList.contains("active"),
          autoAmb: document.getElementById("popAutoAmbientBtn").classList.contains("active"),
          autoRhy: document.getElementById("popAutoRhythmBtn").classList.contains("active"),
          focusLabel: document.getElementById("popFocusLabel").textContent.trim(),
          focusStopHidden: document.getElementById("popFocusStopBtn").hidden,
          brightVal: document.getElementById("popBrightVal").textContent.trim(),
          brightPct: document.getElementById("popBrightSlider").style.getPropertyValue("--pct"),
          ctVal: document.getElementById("popCtVal").textContent.trim(),
          guardTitle: document.getElementById("popGuardOpenBtn").textContent.trim(),
          noLegacyFooter: document.querySelector(".pop-footer") === null,
          footDashVisible: !document.getElementById("footDashBtn").hidden,
          footDashText: document.getElementById("footDashBtn").textContent.replace(/\\s+/g, " ").trim(),
        })`);
        assert.equal(snap.glowTitle, "光感");
        assert.ok(snap.glowTooltip.includes("米家屏幕挂灯 1S") && snap.glowTooltip.includes("65 lx"));
        assert.equal(snap.powerLabel, "已开");
        assert.equal(snap.powerPressed, "true");
        assert.equal(snap.autoPower, true);
        assert.equal(snap.autoAmb, true);
        assert.equal(snap.autoRhy, false);
        assert.equal(snap.focusLabel, "专注 25m");
        assert.equal(snap.focusStopHidden, true);
        assert.equal(snap.brightVal, "65%");
        assert.ok(snap.brightPct.endsWith("%"));
        assert.equal(snap.ctVal, "4200K");
        assert.equal(snap.guardTitle, "随身");
        assert.equal(snap.noLegacyFooter, true);
        assert.equal(snap.footDashVisible, true);
        assert.ok(snap.footDashText.includes("打开完整面板"));

        await page.click("#footDashBtn");
        await sleep(80);
        const uiLog = await server.testGetLog();
        assert.ok(uiLog.some((e) => e.action === "open_dashboard" && e.body?.tab === null));
        page.assertZeroErrors("T1-01");
      } finally {
        await page.close();
      }
    });

    it("T1-02: Popover #popPowerBtn toggles /api/power, aria-pressed, #popPowerLabel, and .is-lit card state", async () => {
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
        assert.equal(
          await page.evaluate(`document.getElementById("popPowerLabel").textContent.trim()`),
          "已关",
        );

        await page.click("#popPowerBtn");
        await page.waitFor(
          'document.getElementById("popPowerBtn").getAttribute("aria-pressed") === "true"',
          { label: "popPowerBtn on" },
        );
        const onState = await server.apiGet("/api/state");
        assert.equal(onState.data.last_known_power, true);
        assert.equal(
          await page.evaluate(`document.getElementById("popPowerLabel").textContent.trim()`),
          "已开",
        );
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
          'document.getElementById("popCtVal").textContent.trim() === "3600K"',
          { label: "popCtVal 3600K" },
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

    it("T1-04: Popover #popFocusPillBtn/#popFocusStopBtn run focus lifecycle and #popRestoreBtn clears manual override", async () => {
      const page = await openPopover(browser, server);
      try {
        // 1. Start -> Pause -> Resume -> Stop focus via #popFocusPillBtn & #popFocusStopBtn
        await page.click("#popFocusPillBtn");
        await page.waitFor(
          'document.getElementById("popFocusPillBtn").getAttribute("aria-pressed") === "true" && !document.getElementById("popFocusStopBtn").hidden',
          { label: "popFocusPillBtn running" },
        );
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "running");

        await page.click("#popFocusPillBtn");
        await page.waitFor(
          'document.getElementById("popFocusLabel").textContent.trim() === "已暂停"',
          { label: "popFocusPillBtn paused" },
        );
        st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "paused_manual");

        await page.click("#popFocusPillBtn");
        await page.waitFor(
          'document.getElementById("popFocusLabel").textContent.trim() === "专注"',
          { label: "popFocusPillBtn resumed" },
        );
        st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "running");

        await page.click("#popFocusStopBtn");
        await page.waitFor(
          'document.getElementById("popFocusStopBtn").hidden && document.getElementById("popFocusClock").hidden',
          { label: "popFocusStopBtn idle" },
        );
        st = await server.apiGet("/api/state");
        assert.equal(st.data.focus.state, "idle");

        // 2. Manual brightness slider reveals #popRestoreBtn; clicking it clears override
        await page.setRangeValue("#popBrightSlider", 80, { commit: true });
        await page.waitFor('!document.getElementById("popRestoreBtn").hidden', {
          label: "popRestoreBtn visible",
        });
        await page.click("#popRestoreBtn");
        await page.waitFor('document.getElementById("popRestoreBtn").hidden', {
          label: "popRestoreBtn hidden after restore",
        });
        st = await server.apiGet("/api/state");
        assert.equal(st.data.manual_brightness_override, false);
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

    it("T1-06: Popover #popMoreMenu & #popBrandBtn resize, switch theme/lang, and trigger dashboard entries", async () => {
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

        // Open auto rules -> sends open_dashboard("auto_rules") and closes menu
        await page.click("#moreRulesBtn");
        await sleep(60);

        // Re-open menu and click #moreDashBtn -> sends open_dashboard(null)
        await page.click("#popMoreBtn");
        await page.waitFor('!document.getElementById("popMoreMenu").hidden');
        await page.click("#moreDashBtn");
        await sleep(60);

        // Click #popBrandBtn -> sends open_dashboard(null)
        await page.click("#popBrandBtn");
        await sleep(80);

        const log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "popover_resize"));
        assert.ok(
          log.some((e) => e.action === "open_dashboard" && e.body?.tab === "auto_rules"),
        );
        assert.ok(
          log.filter((e) => e.action === "open_dashboard" && e.body?.tab === null).length >= 2,
        );
        page.assertZeroErrors("T1-06");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-2: Dashboard Nav & Auto Rules ====================

    it("T1-07: Dashboard all 5 sidebar tabs switch .tab-panel.active, secondary menus collapse by default, and pruned controls stay absent", async () => {
      const page = await openDashboard(browser, server);
      try {
        // Verify all 10+ pruned UI IDs are absent and all 11 secondary menus start collapsed on fresh open
        const audit = await page.evaluate(`({
          presentPruned: ${JSON.stringify(PRUNED_UI_IDS)}.filter((id) => document.getElementById(id) !== null),
          uncollapsedMenus: ${JSON.stringify(SECONDARY_MENU_IDS)}.filter((id) => {
            const el = document.getElementById(id);
            return !el || el.tagName !== "DETAILS" || el.open !== false;
          }),
          guardNavCount: document.querySelectorAll('.nav-btn[data-module="guard"]').length,
        })`);
        assert.deepEqual(audit.presentPruned, [], `Pruned UI IDs still present: ${audit.presentPruned.join(", ")}`);
        assert.deepEqual(
          audit.uncollapsedMenus,
          [],
          `Secondary <details> menus missing or not collapsed by default: ${audit.uncollapsedMenus.join(", ")}`,
        );
        assert.equal(audit.guardNavCount, 1, "Expected single-page 随身 nav button");

        for (const tab of ["rhythm", "devices", "proximity", "settings", "lighting"]) {
          await gotoTab(page, tab);
          await page.waitFor(
            `document.getElementById("tab-${tab}").classList.contains("active")`,
            { label: `tab-${tab} active` },
          );
          const selected = await page.evaluate(
            `document.querySelector('.nav-btn[data-tab="${tab}"]').getAttribute("aria-selected")`,
          );
          assert.equal(selected, "true");
          if (tab === "settings") {
            const subNavHidden = await page.evaluate(`
              document.getElementById("appWindow").getAttribute("data-module") === "settings" &&
              [...document.querySelectorAll(".nav-btn[data-module]")].every(b => b.hidden)
            `);
            assert.equal(subNavHidden, true, "Expected settings tab to hide all module sub-nav buttons");
          }
        }
        assert.equal(DASHBOARD_TABS.length, 5);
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

    it("T1-09: #openAutoDrawerBtn navigates to #tab-devices with collapsed #curveSection, and opening #curveSection renders curves", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")', {
          label: "tab-devices active",
        });
        assert.equal(
          await page.evaluate(`document.getElementById("curveSection").open || document.getElementById("advRulesMenu").open`),
          false,
          "Expected #curveSection and #advRulesMenu to stay collapsed on primary arrival",
        );

        await page.click("#curveSection > summary");
        await page.waitFor('document.getElementById("curveSection").open === true');
        const snap = await page.evaluate(`({
          noLegacyDrawer: document.getElementById("autoRulesDrawer") === null,
          rulesVisible: Boolean(document.getElementById("autoRulesSection")) && !document.getElementById("autoRulesSection").hidden,
          curvesOpen: document.getElementById("curveSection").open === true,
          lampSvgChildren: document.getElementById("lampCurveSvg")?.children.length || 0,
          dispSvgChildren: document.getElementById("displayCurveSvg")?.children.length || 0,
        })`);
        assert.equal(snap.noLegacyDrawer, true);
        assert.equal(snap.rulesVisible, true);
        assert.equal(snap.curvesOpen, true);
        assert.ok(snap.lampSvgChildren > 0, "Expected #lampCurveSvg to have rendered primitives");
        assert.ok(snap.dispSvgChildren > 0, "Expected #displayCurveSvg to have rendered primitives");
        page.assertZeroErrors("T1-09");
      } finally {
        await page.close();
      }
    });

    it("T1-10: #drawerBleLightState shows presence source and #drawerGoBleBtn transitions to #tab-proximity", async () => {
      const page = await openDashboard(browser, server);
      try {
        const bleText = await page.evaluate(
          `document.getElementById("drawerBleLightState").textContent.trim()`,
        );
        assert.ok(bleText.includes("iPhone"), `Expected presence source to include iPhone, got ${bleText}`);

        await page.click("#drawerGoBleBtn");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")', {
          timeoutMs: 4000,
          label: "tab-proximity active after #drawerGoBleBtn",
        });
        assert.equal(
          await page.evaluate(`document.getElementById("appWindow").getAttribute("data-module")`),
          "guard",
        );
        page.assertZeroErrors("T1-10");
      } finally {
        await page.close();
      }
    });

    it("T1-11: #autoRulesSection primary #lockSleepSwitch and #advRulesMenu switches persist config", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        assert.equal(await page.evaluate(`document.getElementById("advRulesMenu").open`), false);

        await page.click("#lockSleepSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');

        await ensureDetailsOpenFor(page, "#clamshellModeSwitch");
        for (const sel of [
          "#clamshellModeSwitch",
          "#lanOnlySwitch",
          "#remoteGuardSwitch",
        ]) {
          await page.click(sel);
          await page.waitFor('!window.LumiClient.isBusy()');
        }

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.off_on_lock_sleep, false);
        assert.equal(st.data.clamshell_mode_enabled, true);
        assert.equal(st.data.auto_lan_only, false);
        assert.equal(st.data.block_remote_unlock, false);
        page.assertZeroErrors("T1-11");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-3: Lighting Curves, Sliders & Display ====================

    it("T1-12: Dashboard #lampPowerBtn, sliders (pointer drag + value), and unified scenes update state (pruned #lampModeDetails absent)", async () => {
      const page = await openDashboard(browser, server);
      try {
        assert.equal(
          await page.evaluate(`document.getElementById("lampModeDetails") === null && document.getElementById("lampModeGrid") === null`),
          true,
        );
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
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.active_scene, "daily");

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

        // Verify #homeDisplayCard compact flow (zero empty white void stretching) & #homeDisplayAutoSwitch toggle
        const dispLayout = await page.evaluate(`(() => {
          const card = document.getElementById("homeDisplayCard").getBoundingClientRect();
          const autoCard = document.getElementById("autoLightingCard").getBoundingClientRect();
          const head = document.querySelector("#homeDisplayCard .sub-card-head").getBoundingClientRect();
          const slider = document.querySelector("#homeDisplayCard .compact-slider").getBoundingClientRect();
          const autoRow = document.querySelector("#homeDisplayCard .display-auto-row").getBoundingClientRect();
          return {
            cardHeight: card.height,
            autoCardHeight: autoCard.height,
            gapHeadToSlider: slider.top - head.bottom,
            gapSliderToAuto: autoRow.top - slider.bottom,
          };
        })()`);
        assert.ok(dispLayout.cardHeight < dispLayout.autoCardHeight - 20, `Expected compact #homeDisplayCard (< autoLightingCard), got ${JSON.stringify(dispLayout)}`);
        assert.ok(dispLayout.gapHeadToSlider <= 22 && dispLayout.gapSliderToAuto <= 22, `Unexpected vertical void in #homeDisplayCard: ${JSON.stringify(dispLayout)}`);

        await page.click("#homeDisplayAutoSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(
          await page.evaluate(`document.getElementById("homeDisplayModeNote").textContent.trim()`),
          "手动控制",
        );
        const stOff = await server.apiGet("/api/state");
        assert.equal(stOff.data.display_auto_brightness_enabled, false);

        await page.click("#homeDisplayAutoSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        const stOn = await server.apiGet("/api/state");
        assert.equal(stOn.data.display_auto_brightness_enabled, true);
        page.assertZeroErrors("T1-13");
      } finally {
        await page.close();
      }
    });

    it("T1-14: #homeDisplayRestoreBtn appears on manual override and restores auto dimming (duplicate #displayRestoreBtn pruned)", async () => {
      await server.testSetState({ manual_display_brightness_override: true, last_display_brightness: 85 });
      const page = await openDashboard(browser, server);
      try {
        assert.equal(await page.evaluate(`document.getElementById("displayRestoreBtn")`), null);
        await page.waitFor('!document.getElementById("homeDisplayRestoreBtn").hidden');
        await page.click("#homeDisplayRestoreBtn");
        await page.waitFor('document.getElementById("homeDisplayRestoreBtn").hidden');
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.manual_display_brightness_override, false);
        assert.equal(st.data.display_gamma_fallback, true);
        page.assertZeroErrors("T1-14");
      } finally {
        await page.close();
      }
    });

    it("T1-15: Lux threshold split — #luxPresetChips & #useCurrentLuxBtn save als_gate_lux while #brightThresholdRange saves bright_lux_threshold", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click("#openAutoDrawerBtn");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        // Initially #alsGateSwitch is off so #alsThresholdControls is hidden
        assert.equal(
          await page.evaluate(`document.getElementById("alsThresholdControls").hidden`),
          true,
        );

        await page.click("#alsGateSwitch");
        await page.waitFor('!document.getElementById("alsThresholdControls").hidden');
        await page.waitFor('!window.LumiClient.isBusy()');

        await page.click('#luxPresetChips [data-lux="180"]');
        await page.waitFor(
          'document.querySelector(\'#luxPresetChips [data-lux="180"]\').classList.contains("active")',
        );
        await page.waitFor('!window.LumiClient.isBusy()');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.als_gate_enabled, true);
        assert.equal(st.data.als_gate_lux, 180);
        assert.equal(st.data.bright_lux_threshold, 100);

        await page.click("#useCurrentLuxBtn");
        await page.waitFor(
          '!document.querySelector(\'#luxPresetChips [data-lux="180"]\').classList.contains("active")',
        );
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.als_gate_lux, 65);
        assert.equal(st.data.bright_lux_threshold, 100);

        await ensureDetailsOpenFor(page, "#brightThresholdRange");
        await page.setRangeValue("#brightThresholdRange", 220, { commit: true });
        await sleep(320);
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.bright_lux_threshold, 220);
        assert.equal(st.data.als_gate_lux, 65);

        // Turning off #alsGateSwitch hides #alsThresholdControls again
        await page.click("#alsGateSwitch");
        await page.waitFor('document.getElementById("alsThresholdControls").hidden');
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.als_gate_enabled, false);
        page.assertZeroErrors("T1-15");
      } finally {
        await page.close();
      }
    });

    it("T1-16: #lampMinRange and #lampMaxRange inside collapsed #curveSection update #lampCurveSvg and persist min/max brightness", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        assert.equal(
          await page.evaluate(`document.getElementById("curveSection").open`),
          false,
        );
        await ensureDetailsOpenFor(page, "#lampMinRange");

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

    it("T1-17: Display curve sliders (#dispMinRange/#dispMaxRange/#dispMaxLuxRange) inside collapsed #curveSection update #displayCurveSvg", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        assert.equal(
          await page.evaluate(`document.getElementById("curveSection").open`),
          false,
        );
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
        await gotoTab(page, "rhythm");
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
        await gotoTab(page, "rhythm");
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

    it("T1-20: Break enable, interval/duration chips, #breakDaytimeGlowSwitch in #breakSecMenu & #breakResetBtn reset break meter", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "rhythm");
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        assert.equal(
          await page.evaluate(
            `document.getElementById("breakSecMenu").open === false && document.getElementById("breakNaturalResetChips") === null && document.getElementById("cueGlowCard") === null`,
          ),
          true,
        );

        await page.click("#breakEnabledSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#breakIntervalChips [data-break-int="30"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(page, "#breakDurationChips");
        await page.click('#breakDurationChips [data-break-dur="30"]');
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
        assert.equal(st.data.break_natural_reset_minutes, 3);
        assert.equal(st.data.cue_daytime_glow_enabled, false);
        assert.equal(st.data.break_reminder.accumulated_seconds, 0);
        page.assertZeroErrors("T1-20");
      } finally {
        await page.close();
      }
    });

    it("T1-21: #rhythmGoDeskBtn navigates to #tab-lighting; #homeRhythmSwitch enables rhythm, updates #rhythmStateTag & #lampRhythmBadge", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "rhythm");
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        const beforeSnap = await page.evaluate(`({
          noLegacySwitch: document.getElementById("rhythmEnabledSwitch") === null,
          goDeskVisible: !document.getElementById("rhythmGoDeskBtn").hidden,
          tagOk: document.getElementById("rhythmStateTag").classList.contains("ok"),
        })`);
        assert.equal(beforeSnap.noLegacySwitch, true);
        assert.equal(beforeSnap.goDeskVisible, true);
        assert.equal(beforeSnap.tagOk, false);

        await page.click("#rhythmGoDeskBtn");
        await page.waitFor('document.getElementById("tab-lighting").classList.contains("active")');
        await page.click("#homeRhythmSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.waitFor('!document.getElementById("lampRhythmBadge").hidden');

        await gotoTab(page, "rhythm");
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        const afterSnap = await page.evaluate(`({
          goDeskHidden: document.getElementById("rhythmGoDeskBtn").hidden,
          tagOk: document.getElementById("rhythmStateTag").classList.contains("ok"),
          curveCount: document.getElementById("rhythmCurveSvg")?.children.length || 0,
        })`);
        assert.equal(afterSnap.goDeskHidden, true);
        assert.equal(afterSnap.tagOk, true);
        assert.ok(afterSnap.curveCount > 0);
        page.assertZeroErrors("T1-21");
      } finally {
        await page.close();
      }
    });

    it("T1-22: Rhythm stage CT/cap sliders update config and #rhythmRestoreBtn clears manual grace", async () => {
      await server.testSetState({ rhythm_enabled: true, rhythm: { manual_grace: true } });
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "rhythm");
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
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await sleep(80);
        let log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "ble_scan_start"));

        await gotoTab(page, "lighting");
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
        await gotoTab(page, "proximity");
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

    it("T1-25: Proximity #bleStateSeg, 4 core switches, #bleMoreActionsMenu switches, and automatic backend defaults persist", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        assert.equal(
          await page.evaluate(`
            document.getElementById("bleMoreActionsMenu").open === false &&
            document.getElementById("bleBackupMenu").open === false &&
            document.getElementById("bleAuthCard").open === false &&
            document.getElementById("bleDiagDetails").open === false
          `),
          true,
        );

        // 3-state segmented control: on -> paused -> off -> on
        await page.click('#bleStateSeg [data-ble-state="paused"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.enabled, true);
        assert.equal(st.data.ble.paused, true);
        assert.equal(await page.evaluate(`!document.getElementById("blePausedTag").hidden`), true);

        await page.click('#bleStateSeg [data-ble-state="off"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.enabled, false);
        assert.equal(st.data.ble.paused, false);

        await page.click('#bleStateSeg [data-ble-state="on"]');
        await page.waitFor('!window.LumiClient.isBusy()');

        // 4 primary core switches on single-column #bleActionRows
        for (const id of [
          "#bleWakeSwitch",
          "#bleAutoUnlockSwitch",
          "#bleAutoLockSwitch",
          "#bleLightSyncSwitch",
        ]) {
          await page.click(id);
          await page.waitFor('!window.LumiClient.isBusy()');
        }

        // Secondary switches inside collapsed #bleMoreActionsMenu
        await ensureDetailsOpenFor(page, "#bleSleepDispSwitch");
        for (const id of ["#bleSleepDispSwitch", "#blePauseMediaSwitch"]) {
          await page.click(id);
          await page.waitFor('!window.LumiClient.isBusy()');
        }

        st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.enabled, true);
        assert.equal(st.data.ble.paused, false);
        assert.equal(st.data.ble.wake_without_unlocking, false);
        assert.equal(st.data.ble.use_screensaver, false);
        assert.equal(st.data.ble.scan_min_rssi, -85);
        assert.equal(st.data.ble.notify_on_lock, false);
        assert.equal(st.data.ble.away_lock_guard_enabled, true);
        assert.equal(st.data.ble.away_lock_guard_interval_minutes, 5);
        assert.equal(st.data.ble.wake_on_proximity, false);
        assert.equal(st.data.ble.auto_unlock_enabled, false);
        assert.equal(st.data.ble.auto_lock_enabled, false);
        assert.equal(st.data.ble.sleep_display_on_lock, true);
        assert.equal(st.data.ble.pause_now_playing, true);
        assert.equal(st.data.ble.light_sync_enabled, false);
        page.assertZeroErrors("T1-25");
      } finally {
        await page.close();
      }
    });

    it("T1-26: Proximity #bleAuthCard auto-opens when permissions incomplete, auto-collapses when ready, and invokes auth actions", async () => {
      await server.testSetState({ ble: { accessibility_trusted: false } });
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        assert.equal(
          await page.evaluate(
            `document.getElementById("bleAuthCard").open === true && document.getElementById("bleAuthReadyBadge").classList.contains("warn")`,
          ),
          true,
          "Expected #bleAuthCard to auto-open with .warn badge when Accessibility is missing",
        );
        await server.testClearLog();

        for (const sel of [
          "#bleLockNowBtn",
          "#bleClearPwBtn",
          "#bleSetPwBtn",
          "#bleReqAxBtn",
        ]) {
          await page.click(sel);
          await page.waitFor('!window.LumiClient.isBusy()');
        }
        // Once #bleReqAxBtn satisfies the final prerequisite, #bleAuthCard auto-collapses with .ok badge!
        assert.equal(
          await page.evaluate(
            `document.getElementById("bleAuthCard").open === false && document.getElementById("bleAuthReadyBadge").classList.contains("ok")`,
          ),
          true,
          "Expected #bleAuthCard to auto-collapse with .ok badge once all prerequisites are ready",
        );

        await ensureDetailsOpenFor(page, "#bleOpenAxBtn");
        for (const sel of ["#bleOpenAxBtn", "#bleOpenBtBtn"]) {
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

    it("T1-27: Single-page #tab-proximity #bleDiagDetails & nested #bleAdvTimingMenu render 4-stage diagnostics, RSSI sliders, localized duration chips, and passive switch", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        assert.equal(
          await page.evaluate(
            `document.getElementById("bleDiagDetails").open === false && document.getElementById("bleAdvTimingMenu").open === false && document.getElementById("bleEventScriptSwitch") === null`,
          ),
          true,
        );

        await ensureDetailsOpenFor(page, "#bleUnlockRssiRange");
        assert.equal(
          await page.evaluate(`document.getElementById("bleAdvTimingMenu").open`),
          false,
          "Expected nested #bleAdvTimingMenu to remain collapsed when opening #bleDiagDetails",
        );

        const advSnap = await page.evaluate(`({
          tagName: document.getElementById("bleAdvancedDetails")?.tagName,
          stagesOk: ["bleStage1","bleStage2","bleStage3"].every(id => document.getElementById(id).classList.contains("ok")) &&
            document.getElementById("bleStage4Val").textContent.includes("09:10:00"),
          dur30s: document.querySelector('#bleTimeoutChips [data-val="30"]')?.textContent.trim(),
          dur2m: document.querySelector('#bleTimeoutChips [data-val="120"]')?.textContent.trim(),
        })`);
        assert.equal(advSnap.tagName, "DIV");
        assert.equal(advSnap.stagesOk, true);
        assert.equal(advSnap.dur30s, "30 秒");
        assert.equal(advSnap.dur2m, "2 分钟");

        await page.setRangeValue("#bleUnlockRssiRange", -58, { commit: true });
        await sleep(340);
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#bleLockDelayChips [data-val="15"]');
        await page.waitFor('!window.LumiClient.isBusy()');

        await ensureDetailsOpenFor(page, "#bleApproachDelayChips");
        await page.click('#bleApproachDelayChips [data-val="2"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click('#bleTimeoutChips [data-val="120"]');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#blePassiveSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.unlock_rssi, -58);
        assert.equal(st.data.ble.approach_delay, 2);
        assert.equal(st.data.ble.lock_delay, 15);
        assert.equal(st.data.ble.signal_timeout, 120);
        assert.equal(st.data.ble.passive_mode, true);
        assert.equal(st.data.ble.run_event_script, false);
        page.assertZeroErrors("T1-27");
      } finally {
        await page.close();
      }
    });

    // ==================== REQ-6: Mijia Picker, Light Groups, Two-Block Popover & Auto-Update ====================

    it("T1-28: #primaryPickerList selects primary light and updates state", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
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
        await gotoTab(page, "devices");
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
        await gotoTab(page, "devices");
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

    it("T1-31: Legacy group_devices fallback controls grp_default in Dashboard and renders clean two-card Popover", async () => {
      await server.testReset("legacy_group");
      const pop = await openPopover(browser, server);
      try {
        const noLegacyGroupBar = await pop.evaluate(
          `document.getElementById("popGroupBar") === null && !document.getElementById("popSlidersWrap").hidden`,
        );
        assert.equal(noLegacyGroupBar, true);
        pop.assertZeroErrors("T1-31 popover");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server);
      try {
        await gotoTab(dash, "devices");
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
    });

    it("T1-32: Two-Block Popover renders 光感 + 随身 (#popGuardCard) with #popBlePauseBtn, unlock/lock toggles, lock-now, and module entry buttons", async () => {
      const pop = await openPopover(browser, server);
      try {
        await server.testClearLog();
        const snap = await pop.evaluate(`({
          guardVisible: Boolean(document.getElementById("popGuardCard")) && !document.getElementById("popGuardCard").hidden,
          dotNear: document.getElementById("popGuardStatusDot")?.classList.contains("is-near"),
          pillText: document.getElementById("popGuardStatusPill")?.textContent.trim() || "",
          subText: document.getElementById("popGuardSub")?.textContent.trim() || "",
          noLegacyPauseInMenu: document.getElementById("moreBlePauseBtn") === null,
          noLegacySeg: document.getElementById("popBleStateSeg") === null,
          unlockPressed: document.getElementById("popBleUnlockBtn")?.getAttribute("aria-pressed"),
          lockPressed: document.getElementById("popBleLockBtn")?.getAttribute("aria-pressed"),
          pauseText: document.getElementById("popBlePauseBtn")?.textContent.trim(),
          pausePressed: document.getElementById("popBlePauseBtn")?.getAttribute("aria-pressed"),
        })`);
        assert.equal(snap.guardVisible, true);
        assert.equal(snap.dotNear, true);
        assert.equal(snap.pillText, "在身边");
        assert.ok(snap.subText.includes("iPhone"), `Expected #popGuardSub to display bound device iPhone, got: ${snap.subText}`);
        assert.ok(snap.subText.includes("-55 dBm"), `Expected #popGuardSub to display RSSI -55 dBm, got: ${snap.subText}`);
        assert.equal(snap.noLegacyPauseInMenu, true);
        assert.equal(snap.noLegacySeg, true);
        assert.equal(snap.unlockPressed, "true");
        assert.equal(snap.lockPressed, "true");
        assert.equal(snap.pauseText, "暂停");
        assert.equal(snap.pausePressed, "false");

        // 3-state #popBlePauseBtn in Popover: pause -> resume -> enable from off
        await pop.click("#popBlePauseBtn");
        await pop.waitFor('document.getElementById("popBlePauseBtn").getAttribute("aria-pressed") === "true"');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.enabled, true);
        assert.equal(st.data.ble.paused, true);

        await pop.click("#popBlePauseBtn");
        await pop.waitFor('document.getElementById("popBlePauseBtn").getAttribute("aria-pressed") === "false"');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.paused, false);

        await server.testSetState({ ble_enabled: false });
        await pop.evaluate(`window.__lbRefresh()`);
        await pop.waitFor('document.getElementById("popBlePauseBtn").textContent.trim() === "开启"');
        await pop.click("#popBlePauseBtn");
        await pop.waitFor('document.getElementById("popBlePauseBtn").textContent.trim() === "暂停"');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.enabled, true);
        assert.equal(st.data.ble.paused, false);

        // Quick toggles & lock now
        await pop.click("#popBleUnlockBtn");
        await pop.waitFor('document.getElementById("popBleUnlockBtn").getAttribute("aria-pressed") === "false"');
        await pop.click("#popBleLockBtn");
        await pop.waitFor('document.getElementById("popBleLockBtn").getAttribute("aria-pressed") === "false"');
        await pop.click("#popBleLockNowBtn");
        await pop.waitFor('!window.LumiClient.isBusy()');

        st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.auto_unlock_enabled, false);
        assert.equal(st.data.ble.auto_lock_enabled, false);

        await pop.click("#popGlowOpenBtn");
        await sleep(60);
        await pop.click("#popGuardOpenBtn");
        await sleep(60);

        const log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "ble_lock_now"));
        assert.ok(log.some((e) => e.action === "open_dashboard" && e.body?.tab === "lighting"));
        assert.ok(log.some((e) => e.action === "open_dashboard" && e.body?.tab === "proximity"));
        pop.assertZeroErrors("T1-32");
      } finally {
        await pop.close();
      }
    });

    it("T1-33: In-app Auto-Update flow (#aboutCard check -> available/ready + release notes -> #footUpdateBadge & #popUpdateBar -> update_install)", async () => {
      await server.testSetState({
        mock_latest_release: {
          version: "2.2.0",
          release_notes: "- 光感 / 随身双板块分屏\n- 内置签名校验自动更新",
          can_install: true,
        },
      });
      const dash = await openDashboard(browser, server);
      try {
        await gotoTab(dash, "settings");
        await dash.waitFor('document.getElementById("tab-settings").classList.contains("active")');
        assert.equal(
          await dash.evaluate(`document.getElementById("aboutVersionTag").textContent.trim()`),
          "v2.1.2",
        );

        // Toggle #autoUpdateSwitch off so manual check stops at 'available' first
        await dash.click("#autoUpdateSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        let st = await server.apiGet("/api/state");
        assert.equal(st.data.auto_update_enabled, false);

        // Step 1: Check for updates -> 'available'
        await dash.click("#updateActionBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.waitFor('!document.getElementById("updateNotesBox").hidden');
        const availSnap = await dash.evaluate(`({
          notes: document.getElementById("updateNotesBox").textContent,
          footBadgeVisible: !document.getElementById("footUpdateBadge").hidden,
        })`);
        assert.ok(availSnap.notes.includes("光感 / 随身双板块分屏"));
        assert.equal(availSnap.footBadgeVisible, true);

        // Step 2: Download update -> 'ready'
        await dash.click("#updateActionBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.update.state, "ready");
        assert.equal(st.data.update.can_install, true);

        // Re-enable #autoUpdateSwitch and verify persistence
        await dash.click("#autoUpdateSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        st = await server.apiGet("/api/state");
        assert.equal(st.data.auto_update_enabled, true);
        dash.assertZeroErrors("T1-33 dash");
      } finally {
        await dash.close();
      }

      // Step 3: Popover shows #popUpdateBar in 'ready' state and triggers update_install
      const pop = await openPopover(browser, server);
      try {
        await server.testClearLog();
        await pop.waitFor('!document.getElementById("popUpdateBar").hidden');
        const barText = await pop.evaluate(`document.getElementById("popUpdateText").textContent.trim()`);
        assert.ok(barText.includes("2.2.0"), `Expected #popUpdateText to mention 2.2.0, got: ${barText}`);

        await pop.click("#popUpdateBtn");
        await pop.waitFor('!window.LumiClient.isBusy()');
        const log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "update_install"));
        pop.assertZeroErrors("T1-33 pop");
      } finally {
        await pop.close();
      }
    });

    // ==================== REQ-7: Settings & Diagnostics ====================

    it("T1-34: #langSeg switches language (auto -> zh -> en) updating [data-i18n], [data-dur-sec], and document.documentElement.lang", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "settings");
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');

        await page.click('#langSeg [data-lang="en"]');
        await page.waitFor('document.documentElement.lang === "en"');
        await page.waitFor('!window.LumiClient.isBusy()');
        assert.equal(
          await page.evaluate(`document.querySelector('#tab-settings h1').textContent.trim()`),
          "Settings",
        );
        const enDur = await page.evaluate(`({
          s30: document.querySelector('#breakDurationChips [data-break-dur="30"]')?.textContent.trim(),
          m2: document.querySelector('#breakDurationChips [data-break-dur="120"]')?.textContent.trim(),
        })`);
        assert.equal(enDur.s30, "30s");
        assert.equal(enDur.m2, "2 min");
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
        const zhDur = await page.evaluate(`({
          s30: document.querySelector('#breakDurationChips [data-break-dur="30"]')?.textContent.trim(),
          m2: document.querySelector('#breakDurationChips [data-break-dur="120"]')?.textContent.trim(),
        })`);
        assert.equal(zhDur.s30, "30 秒");
        assert.equal(zhDur.m2, "2 分钟");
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
        await gotoTab(page, "settings");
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

    it("T1-36: Settings renders 2 clean cards (no #systemStatusPills) and toggles #settingsFocusMenubarSwitch & #autoUpdateSwitch", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "settings");
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');

        const layoutSnap = await page.evaluate(`({
          noPills: document.getElementById("systemStatusPills") === null,
          cardCount: document.querySelectorAll("#tab-settings .card").length,
          aboutHasActions: Boolean(
            document.querySelector("#aboutCard #openLogBtn") &&
            document.querySelector("#aboutCard #quitAppBtn")
          ),
        })`);
        assert.equal(layoutSnap.noPills, true);
        assert.equal(layoutSnap.cardCount, 2);
        assert.equal(layoutSnap.aboutHasActions, true);

        await page.click("#settingsFocusMenubarSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#autoUpdateSwitch");
        await page.waitFor('!window.LumiClient.isBusy()');

        const st = await server.apiGet("/api/state");
        assert.equal(st.data.menubar_show_focus_timer, true);
        assert.equal(st.data.auto_update_enabled, false);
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
          await gotoTab(page, "settings");
          await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');
          await server.testClearLog();

          await page.click("#openAtLoginSwitch");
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

    it("T1-38: Diagnostics buttons (#probeLanBtn & #syncActionBtn inside #mijiaDiagMenu; #openLogBtn & #quitAppBtn in #aboutCard) invoke expected actions", async () => {
      const page = await openDashboard(browser, server);
      try {
        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        assert.equal(await page.evaluate(`document.getElementById("mijiaDiagMenu").open`), false);
        await ensureDetailsOpenFor(page, "#probeLanBtn");
        await server.testClearLog();

        await page.click("#probeLanBtn");
        await page.waitFor('document.getElementById("toast").classList.contains("show")');
        await page.waitFor('!window.LumiClient.isBusy()');
        await page.click("#syncActionBtn");
        await page.waitFor('!window.LumiClient.isBusy()');

        await gotoTab(page, "settings");
        await page.waitFor('document.getElementById("tab-settings").classList.contains("active")');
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
