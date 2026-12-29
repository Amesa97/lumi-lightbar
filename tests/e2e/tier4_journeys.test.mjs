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
  assertPopoverIntegrity,
  gotoTab,
} from "./helpers.mjs";

const chrome = checkChromeAvailability();

describe(
  "Tier 4: Real-World End-to-End User Journeys (T4-01..T4-08)",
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

    it("T4-01: First-run onboarding & device setup (bind lamp -> create group -> pair BLE -> verify Popover)", async () => {
      await server.testReset("unpaired");
      const dash = await openDashboard(browser, server);
      try {
        await assertNoHorizontalOverflow(dash, "T4-01 initial");
        await gotoTab(dash, "devices");
        await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');

        // 1. Bind primary lamp
        await dash.click("#primaryPickerList .picker-item:first-child");
        await dash.waitFor('!window.LumiClient.isBusy()');

        // 2. Create multi-light group
        await dash.click("#newLightGroupBtn");
        await dash.waitFor('!document.getElementById("groupComposerBox").hidden');
        await dash.setInputValue("#groupNameInput", "书房桌面", { pressEnter: false });
        await dash.click("#groupSelectAllBtn");
        await dash.click("#groupSaveBtn");
        await dash.waitFor('document.getElementById("groupComposerBox").hidden');

        // 3. Pair BLE device
        await gotoTab(dash, "proximity");
        await dash.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await dash.click("#bleDeviceDropdownBtn");
        await dash.waitFor('!document.getElementById("bleDeviceDropdownMenu").hidden');
        await dash.clickByText("#bleDeviceDropdownMenu", ".ble-opt-btn", "iPhone");
        await dash.waitFor('!window.LumiClient.isBusy()');

        // 4. Switch to Lighting tab and verify bound device + group
        await gotoTab(dash, "lighting");
        await dash.waitFor('document.getElementById("tab-lighting").classList.contains("active")');
        await assertNoHorizontalOverflow(dash, "T4-01 bound");
        dash.assertZeroErrors("T4-01 dash");
      } finally {
        await dash.close();
      }

      const pop = await openPopover(browser, server);
      try {
        await assertNoHorizontalOverflow(pop, "T4-01 pop");
        await assertPopoverIntegrity(pop, "T4-01 pop");
        const popSnap = await pop.evaluate(`({
          slidersVisible: !document.getElementById("popSlidersWrap").hidden,
          glowTitleAttr: document.getElementById("popGlowOpenBtn").getAttribute("title") || "",
          powerLabel: document.getElementById("popPowerLabel").textContent.trim(),
          guardVisible: !document.getElementById("popGuardCard").hidden,
          guardStatus: document.getElementById("popGuardStatusPill").textContent.trim(),
          guardSub: document.getElementById("popGuardSub").textContent,
        })`);
        assert.equal(popSnap.slidersVisible, true);
        assert.ok(popSnap.glowTitleAttr.includes("米家屏幕挂灯 1S"));
        assert.equal(popSnap.powerLabel, "已开");
        assert.equal(popSnap.guardVisible, true);
        assert.equal(popSnap.guardStatus, "在身边");
        assert.ok(popSnap.guardSub.includes("iPhone"));
        pop.assertZeroErrors("T4-01 pop");
      } finally {
        await pop.close();
      }
    });

    it("T4-02: Evening work session & focus cycle (Popover en/dark -> Drawer -> Focus -> Popover sync)", async () => {
      const pop = await openPopover(browser, server);
      try {
        await pop.click("#popMoreBtn");
        await pop.waitFor('!document.getElementById("popMoreMenu").hidden');
        await pop.click("#moreLangBtn");
        await pop.waitFor('document.documentElement.lang === "en"');
        await pop.waitFor('!window.LumiClient.isBusy()');
        await pop.click("#moreThemeBtn");
        await pop.waitFor('document.documentElement.getAttribute("data-theme") === "dark"');
        await pop.waitFor('!window.LumiClient.isBusy()');
        await pop.click("#moreDashBtn");
        pop.assertZeroErrors("T4-02 pop");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server, { colorScheme: "dark" });
      try {
        assert.equal(await dash.evaluate(`document.documentElement.lang`), "en");
        assert.equal(
          await dash.evaluate(`document.documentElement.getAttribute("data-theme")`),
          "dark",
        );

        // Navigate to #tab-devices via #openAutoDrawerBtn, adjust split lux gate & curve, toggle LAN-only
        await dash.click("#openAutoDrawerBtn");
        await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await dash.click("#alsGateSwitch");
        await dash.waitFor('!document.getElementById("alsThresholdControls").hidden');
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click('#luxPresetChips [data-lux="130"]');
        await dash.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(dash, "#brightThresholdRange");
        await dash.setRangeValue("#brightThresholdRange", 180, { commit: true });
        await sleep(320);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.setRangeValue("#lampMinRange", 30, { commit: true });
        await sleep(320);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(dash, "#lanOnlySwitch");
        await dash.click("#lanOnlySwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');

        // Focus workflow on Rhythm tab
        await gotoTab(dash, "rhythm");
        await dash.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        await ensureDetailsOpenFor(dash, "#focusLightSwitch");
        await dash.click("#focusLightSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.setInputValue("#focusCustomMinInput", "35", {
          triggerChange: true,
          pressEnter: INCLUDE_M1,
        });
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click("#focusStartBtn");
        await dash.waitFor('!document.getElementById("focusPauseBtn").hidden');
        await dash.click("#focusPauseBtn");
        await dash.waitFor('!document.getElementById("focusResumeBtn").hidden');
        await dash.click("#focusResumeBtn");
        await dash.waitFor('!document.getElementById("focusPauseBtn").hidden');
        await dash.click("#focusStopBtn");
        await dash.waitFor('!document.getElementById("focusStartBtn").hidden');
        await assertNoHorizontalOverflow(dash, "T4-02 dash");
        dash.assertZeroErrors("T4-02 dash");
      } finally {
        await dash.close();
      }

      const popVerify = await openPopover(browser, server, { colorScheme: "dark" });
      try {
        assert.equal(await popVerify.evaluate(`document.documentElement.lang`), "en");
        assert.equal(
          await popVerify.evaluate(`document.documentElement.getAttribute("data-theme")`),
          "dark",
        );
        assert.equal(
          await popVerify.evaluate(`document.getElementById("popFocusLabel").textContent.trim()`),
          "Focus 35m",
        );
        await assertNoHorizontalOverflow(popVerify, "T4-02 popVerify");
        popVerify.assertZeroErrors("T4-02 popVerify");
      } finally {
        await popVerify.close();
      }
    });

    it("T4-03: Circadian rhythm & break tuning (Break chips/reset -> Rhythm curve edits -> manual grace restore)", async () => {
      const dash = await openDashboard(browser, server);
      try {
        await gotoTab(dash, "rhythm");
        await dash.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');

        await dash.click("#breakEnabledSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click('#breakIntervalChips [data-break-int="30"]');
        await dash.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(dash, "#breakDurationChips");
        await dash.click('#breakDurationChips [data-break-dur="30"]');
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click("#breakResetBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');

        // Enable circadian rhythm via #rhythmGoDeskBtn -> #homeRhythmSwitch on #tab-lighting
        await dash.click("#rhythmGoDeskBtn");
        await dash.waitFor('document.getElementById("tab-lighting").classList.contains("active")');
        await dash.click("#homeRhythmSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');

        await gotoTab(dash, "rhythm");
        await dash.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        await ensureDetailsOpenFor(dash, "#rhythmMorningCtRange");

        const svgBefore = await dash.evaluate(`document.getElementById("rhythmCurveSvg").innerHTML`);
        await dash.setRangeValue("#rhythmMorningCtRange", 5800, { commit: true });
        await sleep(380);
        await dash.waitFor('!window.LumiClient.isBusy()');
        const svgAfter = await dash.evaluate(`document.getElementById("rhythmCurveSvg").innerHTML`);
        assert.notEqual(svgAfter, svgBefore);

        // Trigger manual override on lighting tab -> rhythm grace activates -> restore on Rhythm tab
        await gotoTab(dash, "lighting");
        await dash.setRangeValue("#lampCtSlider", 3300, { commit: true });
        await sleep(240);
        await dash.waitFor('!window.LumiClient.isBusy()');

        await gotoTab(dash, "rhythm");
        await dash.waitFor('!document.getElementById("rhythmRestoreBtn").hidden');
        await dash.click("#rhythmRestoreBtn");
        await dash.waitFor('document.getElementById("rhythmRestoreBtn").hidden');

        await assertNoHorizontalOverflow(dash, "T4-03");
        dash.assertZeroErrors("T4-03");
      } finally {
        await dash.close();
      }
    });

    it("T4-04: External display + ambient curve calibration (Home slider -> #goDisplayTabBtn opens #curveSection -> restore auto)", async () => {
      const dash = await openDashboard(browser, server);
      try {
        await dash.setRangeValue("#homeDisplayBrightSlider", 40, { commit: true });
        await sleep(240);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.waitFor('!document.getElementById("homeDisplayRestoreBtn").hidden');

        await dash.click("#goDisplayTabBtn");
        await dash.waitFor(
          'document.getElementById("tab-devices").classList.contains("active") && document.getElementById("curveSection").open === true',
        );

        await dash.setRangeValue("#dispMinRange", 25, { commit: true });
        await sleep(340);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.setRangeValue("#dispMaxLuxRange", 500, { commit: true });
        await sleep(340);
        await dash.waitFor('!window.LumiClient.isBusy()');

        await gotoTab(dash, "lighting");
        await dash.waitFor('document.getElementById("tab-lighting").classList.contains("active")');
        await dash.click("#homeDisplayRestoreBtn");
        await dash.waitFor('document.getElementById("homeDisplayRestoreBtn").hidden');
        await assertNoHorizontalOverflow(dash, "T4-04");
        dash.assertZeroErrors("T4-04");
      } finally {
        await dash.close();
      }
    });

    it("T4-05: Two-block Presence & In-App Auto-Update end-to-end journey", async () => {
      await server.testSetState({
        mock_latest_release: {
          version: "2.2.0",
          release_notes: "- Dual-module UI\n- Signed auto-updater",
          can_install: true,
        },
      });
      const pop = await openPopover(browser, server);
      try {
        await pop.click("#popBlePauseBtn");
        await pop.waitFor('document.getElementById("popBlePauseBtn").getAttribute("aria-pressed") === "true"');
        await pop.click("#popBlePauseBtn");
        await pop.waitFor('document.getElementById("popBlePauseBtn").getAttribute("aria-pressed") === "false"');
        await pop.click("#popGuardOpenBtn");
        await sleep(80);
        pop.assertZeroErrors("T4-05 pop1");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server);
      try {
        await dash.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        // Simplified wake-only mode = #bleWakeSwitch ON + #bleAutoUnlockSwitch OFF (replaces pruned #bleUnlockModeSeg)
        await dash.click("#bleAutoUnlockSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        const bleSt = (await server.apiGet("/api/state")).data.ble;
        assert.equal(bleSt.wake_on_proximity, true);
        assert.equal(bleSt.auto_unlock_enabled, false);
        assert.equal(bleSt.wake_without_unlocking, false);

        // Click #footVerBtn -> transitions to #tab-settings and hides module sub-nav
        await dash.click("#footVerBtn");
        await dash.waitFor('document.getElementById("tab-settings").classList.contains("active")', {
          timeoutMs: 4000,
        });
        assert.equal(
          await dash.evaluate(`[...document.querySelectorAll(".nav-btn[data-module]")].every(b => b.hidden)`),
          true,
        );

        // Run update check -> ready with auto_update_enabled=true -> #footUpdateBadge & #updateNotesBox visible
        await dash.click("#updateActionBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.waitFor('!document.getElementById("footUpdateBadge").hidden');
        await dash.waitFor('!document.getElementById("updateNotesBox").hidden');
        await assertNoHorizontalOverflow(dash, "T4-05 dash");
        dash.assertZeroErrors("T4-05 dash");
      } finally {
        await dash.close();
      }

      const popInstall = await openPopover(browser, server);
      try {
        await server.testClearLog();
        await popInstall.waitFor('!document.getElementById("popUpdateBar").hidden');
        await popInstall.click("#popUpdateBtn");
        await popInstall.waitFor('!window.LumiClient.isBusy()');
        const log = await server.testGetLog();
        assert.ok(log.some((e) => e.action === "update_install"));
        await assertNoHorizontalOverflow(popInstall, "T4-05 popInstall");
        popInstall.assertZeroErrors("T4-05 popInstall");
      } finally {
        await popInstall.close();
      }
    });

    it("T4-06: Lamp offline -> blind control / LAN probe -> live reconnect recovery", async () => {
      await server.testReset("rpc_unresponsive");
      const pop = await openPopover(browser, server);
      try {
        await pop.waitFor('!document.getElementById("popBanner").hidden');
        // Retry while still offline
        await pop.click("#popBannerBtn");
        await pop.waitFor('document.getElementById("popToast").classList.contains("show")');
        await pop.waitFor('!document.getElementById("popBannerBtn").disabled');

        // Blind power toggle while RPC unresponsive
        await pop.click("#popPowerBtn");
        await pop.waitFor('!window.LumiClient.isBusy()');

        // Bring lamp back online and retry -> banner disappears
        await server.testSetState({
          lan_scan_result_override: {
            ok: true,
            found: true,
            online: true,
            lan_rpc_unresponsive: false,
            lan_uptime_seconds: 3600,
          },
        });
        await pop.click("#popBannerBtn");
        await pop.waitFor('document.getElementById("popBanner").hidden');
        await assertPopoverIntegrity(pop, "T4-06 recovered");
        pop.assertZeroErrors("T4-06");
      } finally {
        await pop.close();
      }
    });

    it("T4-07: Settings, diagnostics & multi-language audit (zh/en/auto, light/dark/auto, probes, zero leaked state)", async () => {
      const dash = await openDashboard(browser, server);
      try {
        await gotoTab(dash, "settings");
        await dash.waitFor('document.getElementById("tab-settings").classList.contains("active")');

        for (const langVal of ["en", "auto", "zh"]) {
          await dash.click(`#langSeg [data-lang="${langVal}"]`);
          await dash.waitFor('!window.LumiClient.isBusy()');
          await assertNoHorizontalOverflow(dash, `T4-07 lang=${langVal}`);
        }

        for (const themeVal of ["dark", "auto", "light"]) {
          await dash.click(`#themeSeg [data-theme="${themeVal}"]`);
          await dash.waitFor('!window.LumiClient.isBusy()');
          await assertNoHorizontalOverflow(dash, `T4-07 theme=${themeVal}`);
        }

        if (INCLUDE_M1) {
          await dash.click("#openAtLoginSwitch");
          await dash.waitFor('!window.LumiClient.isBusy()');
          const stLogin = await server.apiGet("/api/state");
          assert.equal(stLogin.data.open_at_login, true);
        }

        await dash.click("#openLogBtn");

        await gotoTab(dash, "devices");
        await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(dash, "#probeLanBtn");
        await dash.click("#probeLanBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click("#syncActionBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');

        await assertNoHorizontalOverflow(dash, "T4-07 final");
        dash.assertZeroErrors("T4-07");
      } finally {
        await dash.close();
      }
    });

    it("T4-08: 光感 / 随身 split home -> module colors -> segmented switch -> version opens settings", async () => {
      const dash = await openDashboard(browser, server, { keepSplash: true });
      try {
        assert.equal(await dash.evaluate(`!document.getElementById("moduleSplash").hidden`), true);
        await dash.waitFor(`/^v\\d/.test(document.getElementById("splashVerBtn").textContent)`);

        await dash.click('.splash-half[data-module="guard"]');
        await dash.waitFor(`document.getElementById("moduleSplash").hidden`, { timeoutMs: 4000 });
        assert.equal(await dash.evaluate(`document.getElementById("tab-proximity").classList.contains("active")`), true);
        assert.equal(await dash.evaluate(`document.getElementById("appWindow").getAttribute("data-module")`), "guard");
        assert.equal(await dash.evaluate(`document.getElementById("navBtnLighting").hidden`), true);
        assert.equal(await dash.evaluate(`document.getElementById("bleDiagDetails").open`), false);

        await ensureDetailsOpenFor(dash, "#bleUnlockRssiRange");
        assert.equal(await dash.evaluate(`document.getElementById("bleDiagDetails").open`), true);

        await dash.click('.module-seg-btn[data-module="glow"]');
        await dash.waitFor(`document.getElementById("tab-lighting").classList.contains("active")`, { timeoutMs: 4000 });
        assert.equal(await dash.evaluate(`document.getElementById("appWindow").getAttribute("data-module")`), "glow");

        await dash.click("#brandVerBtn");
        await dash.waitFor(`document.getElementById("tab-settings").classList.contains("active")`);
        assert.equal(await dash.evaluate(`document.getElementById("appWindow").getAttribute("data-module")`), "settings");

        await dash.click("#brandHomeBtn .brand-wordmark");
        await dash.waitFor(`!document.getElementById("moduleSplash").hidden`);
        await dash.click("#splashVerBtn");
        await dash.waitFor(`document.getElementById("moduleSplash").hidden && document.getElementById("tab-settings").classList.contains("active")`);
        dash.assertZeroErrors("T4-08");
      } finally {
        await dash.close();
      }
    });
  },
);
