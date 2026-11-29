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
} from "./helpers.mjs";

const chrome = checkChromeAvailability();

describe(
  "Tier 4: Real-World End-to-End User Journeys (T4-01..T4-07)",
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
        await dash.click('.nav-btn[data-tab="devices"]');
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
        await dash.click('.nav-btn[data-tab="proximity"]');
        await dash.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await dash.click("#bleDeviceDropdownBtn");
        await dash.waitFor('!document.getElementById("bleDeviceDropdownMenu").hidden');
        await dash.clickByText("#bleDeviceDropdownMenu", ".ble-opt-btn", "iPhone");
        await dash.waitFor('!window.LumiClient.isBusy()');

        // 4. Switch to Lighting tab and verify bound device + group
        await dash.click('.nav-btn[data-tab="lighting"]');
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
          groupVisible: !document.getElementById("popGroupBar").hidden,
          groupText: document.getElementById("popGroupBar").textContent,
        })`);
        assert.equal(popSnap.slidersVisible, true);
        assert.equal(popSnap.groupVisible, true);
        assert.ok(popSnap.groupText.includes("书房桌面"));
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
        await pop.click("#footDashBtn");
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

        // Open drawer, adjust lux threshold & lamp min/max, toggle LAN-only inside nested details, Escape
        await dash.click("#openAutoDrawerBtn");
        await dash.waitFor('!document.getElementById("autoRulesDrawer").hidden');
        await dash.click("#alsGateSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.setRangeValue("#brightThresholdRange", 130, { commit: true });
        await sleep(320);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.setRangeValue("#lampMinRange", 30, { commit: true });
        await sleep(320);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(dash, "#lanOnlySwitch");
        await dash.click("#lanOnlySwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.pressKey("Escape");
        await dash.waitFor('document.getElementById("autoRulesDrawer").hidden');

        // Focus workflow on Rhythm tab
        await dash.click('.nav-btn[data-tab="rhythm"]');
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
        await assertNoHorizontalOverflow(popVerify, "T4-02 popVerify");
        popVerify.assertZeroErrors("T4-02 popVerify");
      } finally {
        await popVerify.close();
      }
    });

    it("T4-03: Circadian rhythm & break tuning (Break chips/reset -> Rhythm curve edits -> manual grace restore)", async () => {
      const dash = await openDashboard(browser, server);
      try {
        await dash.click('.nav-btn[data-tab="rhythm"]');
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

        await dash.click("#rhythmEnabledSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await ensureDetailsOpenFor(dash, "#rhythmMorningCtRange");

        const svgBefore = await dash.evaluate(`document.getElementById("rhythmCurveSvg").innerHTML`);
        await dash.setRangeValue("#rhythmMorningCtRange", 5800, { commit: true });
        await sleep(380);
        await dash.waitFor('!window.LumiClient.isBusy()');
        const svgAfter = await dash.evaluate(`document.getElementById("rhythmCurveSvg").innerHTML`);
        assert.notEqual(svgAfter, svgBefore);

        // Trigger manual override on lighting tab -> rhythm grace activates -> restore on Rhythm tab
        await dash.click('.nav-btn[data-tab="lighting"]');
        await dash.setRangeValue("#lampCtSlider", 3300, { commit: true });
        await sleep(240);
        await dash.waitFor('!window.LumiClient.isBusy()');

        await dash.click('.nav-btn[data-tab="rhythm"]');
        await dash.waitFor('!document.getElementById("rhythmRestoreBtn").hidden');
        await dash.click("#rhythmRestoreBtn");
        await dash.waitFor('document.getElementById("rhythmRestoreBtn").hidden');

        await assertNoHorizontalOverflow(dash, "T4-03");
        dash.assertZeroErrors("T4-03");
      } finally {
        await dash.close();
      }
    });

    it("T4-04: External display + ambient curve calibration (Home slider -> Devices curve -> restore auto)", async () => {
      const dash = await openDashboard(browser, server);
      try {
        await dash.setRangeValue("#homeDisplayBrightSlider", 40, { commit: true });
        await sleep(240);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.waitFor('!document.getElementById("homeDisplayRestoreBtn").hidden');

        await dash.click('.nav-btn[data-tab="devices"]');
        await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(dash, "#dispMinRange");

        await dash.setRangeValue("#dispMinRange", 25, { commit: true });
        await sleep(340);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.setRangeValue("#dispMaxLuxRange", 500, { commit: true });
        await sleep(340);
        await dash.waitFor('!window.LumiClient.isBusy()');

        await dash.click("#displayRestoreBtn");
        await dash.waitFor('document.getElementById("displayRestoreBtn").hidden');
        await assertNoHorizontalOverflow(dash, "T4-04");
        dash.assertZeroErrors("T4-04");
      } finally {
        await dash.close();
      }
    });

    it("T4-05: Wireless audio & peripheral management + failure recovery", async () => {
      const pop = await openPopover(browser, server);
      try {
        // Disconnect AirPods
        await pop.click("#popWirelessList .pop-w-row .pop-mini-btn");
        await pop.waitFor('!window.LumiClient.isBusy()');

        // Trigger failure on reconnect -> verify error toast (under M1, strictly localized reason, never HTTP 200)
        await server.testSetState({ wireless_fail_next: true });
        await pop.click("#popWirelessList .pop-w-row .pop-mini-btn");
        await pop.waitFor('document.getElementById("popToast").classList.contains("show")');
        if (INCLUDE_M1) {
          const msg = await pop.evaluate(`document.getElementById("popToast").textContent.trim()`);
          assert.equal(msg.includes("HTTP 200"), false);
        }
        await pop.waitFor('!window.LumiClient.isBusy()');
        pop.assertZeroErrors("T4-05 pop");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server);
      try {
        await dash.click('.nav-btn[data-tab="devices"]');
        await ensureDetailsOpenFor(dash, "#wirelessLowBattSwitch");
        await dash.click('#wirelessThreshChips [data-w-thresh="15"]');
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click("#wirelessRefreshBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');

        await dash.click('.nav-btn[data-tab="settings"]');
        await dash.click("#menubarMinBattSwitch");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await assertNoHorizontalOverflow(dash, "T4-05 dash");
        dash.assertZeroErrors("T4-05 dash");
      } finally {
        await dash.close();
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
        await dash.click('.nav-btn[data-tab="settings"]');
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
          const loginSel = await dash.evaluate(`(() => {
            const cbs = [...document.querySelectorAll('#tab-settings input[type="checkbox"]')];
            const extra = cbs.find(el => el.id !== "menubarMinBattSwitch" && el.id !== "settingsFocusMenubarSwitch");
            return extra && extra.id ? "#" + extra.id : null;
          })()`);
          assert.ok(loginSel, "Expected Open-at-Login checkbox in #tab-settings");
          await dash.click(loginSel);
          await dash.waitFor('!window.LumiClient.isBusy()');
          const stLogin = await server.apiGet("/api/state");
          assert.equal(stLogin.data.open_at_login, true);
        }

        await dash.click("#probeLanBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click("#syncActionBtn");
        await dash.waitFor('!window.LumiClient.isBusy()');
        await dash.click("#openLogBtn");

        await assertNoHorizontalOverflow(dash, "T4-07 final");
        dash.assertZeroErrors("T4-07");
      } finally {
        await dash.close();
      }
    });
  },
);
