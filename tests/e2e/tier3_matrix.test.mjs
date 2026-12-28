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
  assertNoHorizontalOverflow,
  assertNoTextClipping,
  assertI18nIntegrity,
  assertDragStripClearance,
  assertPopoverIntegrity,
  gotoTab,
} from "./helpers.mjs";

const chrome = checkChromeAvailability();

function parseAlpha(rgbaStr) {
  const m = String(rgbaStr || "").match(/rgba?\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+(?:\s*,\s*([\d.]+))?\s*\)/);
  if (!m) return 1;
  return m[1] !== undefined ? Number(m[1]) : 1;
}

describe(
  "Tier 3: Cross-Feature & Layout Matrix (T3-01..T3-21)",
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

    // T3-01..T3-04: Popover 328x504 x {zh, en} x {light, dark}
    const popCombos = [
      ["T3-01", "zh", "light"],
      ["T3-02", "zh", "dark"],
      ["T3-03", "en", "light"],
      ["T3-04", "en", "dark"],
    ];
    for (const [tid, lang, theme] of popCombos) {
      it(`${tid}: Popover (328x504) two-block layout, clipping, and i18n integrity for ${lang}/${theme}`, async () => {
        await server.testSetState({
          language: lang,
          ui_theme: theme,
          update: { state: "ready", latest_version: "2.1.0", can_install: true },
        });
        const page = await openPopover(browser, server, {
          viewport: VIEWPORTS.POPOVER,
          colorScheme: theme,
        });
        try {
          assert.equal(
            await page.evaluate(`document.documentElement.getAttribute("data-theme")`),
            theme,
          );
          assert.equal(
            await page.evaluate(`!document.getElementById("popGuardCard").hidden && !document.getElementById("popUpdateBar").hidden`),
            true,
          );
          await assertI18nIntegrity(page, lang, `${tid} pop`);
          await assertNoHorizontalOverflow(page, `${tid} pop`);
          await assertNoTextClipping(page, `${tid} pop`);
          await assertPopoverIntegrity(page, `${tid} pop`);

          // Also check with #popMoreMenu open
          await page.click("#popMoreBtn");
          await page.waitFor('!document.getElementById("popMoreMenu").hidden');
          await assertPopoverIntegrity(page, `${tid} pop menu open`);
          page.assertZeroErrors(tid);
        } finally {
          await page.close();
        }
      });
    }

    // T3-05..T3-08: Dashboard Desktop 956x784 x {zh, en} x {light, dark}
    const deskCombos = [
      ["T3-05", "zh", "light"],
      ["T3-06", "zh", "dark"],
      ["T3-07", "en", "light"],
      ["T3-08", "en", "dark"],
    ];
    for (const [tid, lang, theme] of deskCombos) {
      it(`${tid}: Dashboard Desktop (956x784) all 6 tabs for ${lang}/${theme}`, async () => {
        await server.testSetState({ language: lang, ui_theme: theme, rhythm_enabled: true });
        const page = await openDashboard(browser, server, {
          viewport: VIEWPORTS.DESKTOP,
          colorScheme: theme,
        });
        try {
          assert.equal(
            await page.evaluate(`document.documentElement.getAttribute("data-theme")`),
            theme,
          );

          for (const tab of ["lighting", "rhythm", "devices", "proximity", "proximityAdv", "settings"]) {
            await gotoTab(page, tab);
            await page.waitFor(`document.getElementById("tab-${tab}").classList.contains("active")`);
            await assertI18nIntegrity(page, lang, `${tid} ${tab}`);
            await assertNoHorizontalOverflow(page, `${tid} ${tab}`);
            await assertNoTextClipping(page, `${tid} ${tab}`);
            await assertDragStripClearance(page, `${tid} ${tab}`);
          }

          // Check #rhythmCurveSvg non-zero box on #tab-rhythm
          await gotoTab(page, "rhythm");
          const rhyBox = await page.evaluate(
            `(() => { const r = document.getElementById("rhythmCurveSvg").getBoundingClientRect(); return { width: r.width, height: r.height }; })()`,
          );
          assert.ok(rhyBox.width > 100 && rhyBox.height > 40);

          // Check #lampCurveSvg & #displayCurveSvg non-zero boxes directly inside #curveSection on #tab-devices
          await gotoTab(page, "devices");
          const curveBoxes = await page.evaluate(`(() => {
            const lr = document.getElementById("lampCurveSvg").getBoundingClientRect();
            const dr = document.getElementById("displayCurveSvg").getBoundingClientRect();
            return { lw: lr.width, lh: lr.height, dw: dr.width, dh: dr.height };
          })()`);
          assert.ok(curveBoxes.lw > 100 && curveBoxes.lh > 40);
          assert.ok(curveBoxes.dw > 100 && curveBoxes.dh > 40);
          page.assertZeroErrors(tid);
        } finally {
          await page.close();
        }
      });
    }

    // T3-09..T3-12: Dashboard Compact 760x620 (<820px breakpoint) x {zh, en} x {light, dark}
    const compactCombos = [
      ["T3-09", "zh", "light"],
      ["T3-10", "zh", "dark"],
      ["T3-11", "en", "light"],
      ["T3-12", "en", "dark"],
    ];
    for (const [tid, lang, theme] of compactCombos) {
      it(`${tid}: Dashboard Compact (760x620) single-column collapse & zero overflow for ${lang}/${theme}`, async () => {
        await server.testSetState({ language: lang, ui_theme: theme });
        const page = await openDashboard(browser, server, {
          viewport: VIEWPORTS.COMPACT,
          colorScheme: theme,
        });
        try {
          const cols = await page.evaluate(
            `getComputedStyle(document.getElementById("deskSecondaryGrid")).gridTemplateColumns.trim().split(/\\s+/).length`,
          );
          assert.equal(cols, 1, `Expected 1-column collapse at 760px width, got ${cols}`);

          for (const tab of ["lighting", "rhythm", "devices", "proximity", "proximityAdv", "settings"]) {
            await gotoTab(page, tab);
            await page.waitFor(`document.getElementById("tab-${tab}").classList.contains("active")`);
            await assertI18nIntegrity(page, lang, `${tid} ${tab}`);
            await assertNoHorizontalOverflow(page, `${tid} ${tab}`);
            await assertNoTextClipping(page, `${tid} ${tab}`);
          }
          page.assertZeroErrors(tid);
        } finally {
          await page.close();
        }
      });
    }

    it("T3-13: ui_theme='auto' reacts dynamically to OS prefers-color-scheme in both Popover and Dashboard", async () => {
      await server.testSetState({ ui_theme: "auto" });
      const pop = await openPopover(browser, server, { colorScheme: "light" });
      const dash = await openDashboard(browser, server, { colorScheme: "light" });
      try {
        const popLightBg = await pop.evaluate(`getComputedStyle(document.body).backgroundColor`);
        const dashLightBg = await dash.evaluate(`getComputedStyle(document.body).backgroundColor`);

        await pop.setColorScheme("dark");
        await dash.setColorScheme("dark");
        await pop.waitFor('document.documentElement.getAttribute("data-theme") === "dark"');
        await dash.waitFor('document.documentElement.getAttribute("data-theme") === "dark"');

        const popDarkBg = await pop.evaluate(`getComputedStyle(document.body).backgroundColor`);
        const dashDarkBg = await dash.evaluate(`getComputedStyle(document.body).backgroundColor`);
        assert.notEqual(popDarkBg, popLightBg);
        assert.notEqual(dashDarkBg, dashLightBg);

        pop.assertZeroErrors("T3-13 pop");
        dash.assertZeroErrors("T3-13 dash");
      } finally {
        await pop.close();
        await dash.close();
      }
    });

    it("T3-14: Popover <-> Dashboard shared backend language and theme sync", async () => {
      const pop = await openPopover(browser, server);
      const dash = await openDashboard(browser, server);
      try {
        await pop.click("#popMoreBtn");
        await pop.waitFor('!document.getElementById("popMoreMenu").hidden');
        await pop.click("#moreLangBtn");
        await pop.waitFor('document.documentElement.lang === "en"');

        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('document.documentElement.lang === "en"');

        await gotoTab(dash, "settings");
        await dash.click('#themeSeg [data-theme="dark"]');
        await dash.waitFor('document.documentElement.getAttribute("data-theme") === "dark"');

        await pop.evaluate(`window.__lbRefresh()`);
        await pop.waitFor('document.documentElement.getAttribute("data-theme") === "dark"');

        pop.assertZeroErrors("T3-14 pop");
        dash.assertZeroErrors("T3-14 dash");
      } finally {
        await pop.close();
        await dash.close();
      }
    });

    it("T3-15: Popover <-> Dashboard Focus Timer sync (#popFocusPillBtn/#popFocusStopBtn <-> #tab-rhythm)", async () => {
      const pop = await openPopover(browser, server);
      const dash = await openDashboard(browser, server);
      try {
        // Pick 45m in Dashboard -> Popover #popFocusLabel reflects 45m
        await gotoTab(dash, "rhythm");
        await dash.click('#focusPresetRow [data-focus-min="45"]');
        await dash.waitFor('!window.LumiClient.isBusy()');
        await pop.evaluate(`window.__lbRefresh()`);
        await pop.waitFor(
          'document.getElementById("popFocusLabel").textContent.trim() === "专注 45m"',
        );

        // Start Focus via Popover #popFocusPillBtn -> Dashboard sees running clock
        await pop.click("#popFocusPillBtn");
        await pop.waitFor('!document.getElementById("popFocusClock").hidden && !document.getElementById("popFocusStopBtn").hidden');
        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('!document.getElementById("focusPauseBtn").hidden');

        // Pause Focus via Popover #popFocusPillBtn -> Dashboard sees #focusResumeBtn
        await pop.click("#popFocusPillBtn");
        await pop.waitFor('document.getElementById("popFocusLabel").textContent.trim() === "已暂停"');
        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('!document.getElementById("focusResumeBtn").hidden');

        // Stop Focus in Popover; selecting 25m in Dashboard reflects back to Popover #popFocusLabel
        await pop.click("#popFocusStopBtn");
        await pop.waitFor('document.getElementById("popFocusClock").hidden && document.getElementById("popFocusStopBtn").hidden');
        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('!document.getElementById("focusStartBtn").hidden');
        await dash.click('#focusPresetRow [data-focus-min="25"]');
        await dash.waitFor('!window.LumiClient.isBusy()');
        await pop.evaluate(`window.__lbRefresh()`);
        await pop.waitFor(
          'document.getElementById("popFocusLabel").textContent.trim() === "专注 25m"',
        );

        pop.assertZeroErrors("T3-15 pop");
        dash.assertZeroErrors("T3-15 dash");
      } finally {
        await pop.close();
        await dash.close();
      }
    });

    it("T3-16: Popover <-> Dashboard lighting brightness, scene & restore_lamp_auto sync", async () => {
      const pop = await openPopover(browser, server);
      const dash = await openDashboard(browser, server);
      try {
        await pop.setRangeValue("#popBrightSlider", 76, { commit: true });
        await pop.waitFor('!document.getElementById("popRestoreBtn").hidden');
        await pop.waitFor('!window.LumiClient.isBusy()');

        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('document.getElementById("lampBrightSlider").value === "76"');

        // Apply Work scene in Dashboard -> syncs brightness/CT to Popover
        await dash.click("#sceneWorkBtn");
        await dash.waitFor('document.getElementById("sceneWorkBtn").classList.contains("active")');
        await dash.waitFor('!window.LumiClient.isBusy()');

        await pop.evaluate(`window.__lbRefresh()`);
        await pop.waitFor(
          'document.getElementById("popBrightVal").textContent.trim() === "80%" && document.getElementById("popCtVal").textContent.trim() === "5000K"',
        );

        // Click #popRestoreBtn in Popover -> clears manual override in both Popover & Dashboard
        await pop.click("#popRestoreBtn");
        await pop.waitFor('document.getElementById("popRestoreBtn").hidden');
        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('!document.getElementById("sceneWorkBtn").classList.contains("active")');

        pop.assertZeroErrors("T3-16 pop");
        dash.assertZeroErrors("T3-16 dash");
      } finally {
        await pop.close();
        await dash.close();
      }
    });

    it("T3-17: Popover #moreRulesBtn -> Dashboard #tab-devices (#autoRulesSection) deep-link flow", async () => {
      const pop = await openPopover(browser, server);
      try {
        await pop.click("#popMoreBtn");
        await pop.waitFor('!document.getElementById("popMoreMenu").hidden');
        await pop.click("#moreRulesBtn");
        await sleep(100);
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.pending_dashboard_tab, "auto_rules");
        pop.assertZeroErrors("T3-17 pop");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server);
      try {
        await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        assert.equal(
          await dash.evaluate(`!document.getElementById("autoRulesSection").hidden`),
          true,
        );
        dash.assertZeroErrors("T3-17 dash");
      } finally {
        await dash.close();
      }
    });

    it("T3-18: Popover #popBlePauseBtn <-> Dashboard #bleStateSeg sync & #popGuardOpenBtn -> #tab-proximity deep-link", async () => {
      const pop = await openPopover(browser, server);
      try {
        await pop.click("#popBlePauseBtn");
        await pop.waitFor('document.getElementById("popBlePauseBtn").getAttribute("aria-pressed") === "true"');
        await pop.waitFor('!window.LumiClient.isBusy()');
        await pop.click("#popGuardOpenBtn");
        await sleep(100);
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.ble.paused, true);
        assert.equal(st.data.pending_dashboard_tab, "proximity");
        pop.assertZeroErrors("T3-18 pop");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server);
      try {
        await dash.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        const snap = await dash.evaluate(`({
          mod: document.getElementById("appWindow").getAttribute("data-module"),
          pausedActive: document.querySelector('#bleStateSeg [data-ble-state="paused"]').classList.contains("active"),
          pausedTagVisible: !document.getElementById("blePausedTag").hidden,
        })`);
        assert.equal(snap.mod, "guard");
        assert.equal(snap.pausedActive, true);
        assert.equal(snap.pausedTagVisible, true);
        dash.assertZeroErrors("T3-18 dash");
      } finally {
        await dash.close();
      }
    });

    it("T3-19: Remaining <details> collapsibles (#rhythmStagesDetails, #lampModeDetails) retain open state across module/tab switches", async () => {
      const page = await openDashboard(browser, server);
      try {
        await ensureDetailsOpenFor(page, "#lampModeGrid");
        await gotoTab(page, "rhythm");
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#rhythmMorningCtRange");

        await gotoTab(page, "proximityAdv");
        await page.waitFor('document.getElementById("tab-proximityAdv").classList.contains("active")');
        assert.equal(
          await page.evaluate(`document.getElementById("bleAdvancedDetails").tagName`),
          "DIV",
        );

        await gotoTab(page, "rhythm");
        assert.equal(
          await page.evaluate(`document.getElementById("rhythmStagesDetails").open`),
          true,
        );
        await gotoTab(page, "lighting");
        assert.equal(
          await page.evaluate(`document.getElementById("lampModeDetails").open`),
          true,
        );
        page.assertZeroErrors("T3-19");
      } finally {
        await page.close();
      }
    });

    it("T3-20: Popover ?embed=1 (html.is-embed) renders translucent surface with solid vivid gradient cards in light and dark", async () => {
      for (const theme of ["light", "dark"]) {
        await server.testSetState({ ui_theme: theme });
        const page = await openPopover(browser, server, { embed: true, colorScheme: theme });
        try {
          const info = await page.evaluate(`(() => {
            const isEmbed = document.documentElement.classList.contains("is-embed");
            const dataTheme = document.documentElement.getAttribute("data-theme");
            const htmlBg = getComputedStyle(document.documentElement).backgroundColor;
            const bodyBg = getComputedStyle(document.body).backgroundColor;
            const glowBg = getComputedStyle(document.getElementById("popLampCard")).backgroundImage;
            const guardBg = getComputedStyle(document.getElementById("popGuardCard")).backgroundImage;
            return { isEmbed, dataTheme, htmlBg, bodyBg, glowBg, guardBg };
          })()`);
          assert.equal(info.isEmbed, true);
          assert.equal(info.dataTheme, theme);
          const htmlAlpha = parseAlpha(info.htmlBg);
          const bodyAlpha = parseAlpha(info.bodyBg);
          assert.ok(htmlAlpha > 0.7 && htmlAlpha < 1, `Expected translucent embed html background in ${theme}, got ${info.htmlBg}`);
          assert.ok(bodyAlpha < 1, `Expected transparent embed body background in ${theme}, got ${info.bodyBg}`);
          assert.ok(info.glowBg.includes("linear-gradient"), `Expected solid gradient on #popLampCard, got ${info.glowBg}`);
          assert.ok(info.guardBg.includes("linear-gradient"), `Expected solid gradient on #popGuardCard, got ${info.guardBg}`);
          page.assertZeroErrors(`T3-20 ${theme}`);
        } finally {
          await page.close();
        }
      }
    });

    it("T3-21: Tab 2 Focus & Break are full-width split cards (main controls + always-visible rules) with no dangling half-columns", async () => {
      for (const [lang, viewport, expectSplit] of [
        ["zh", VIEWPORTS.DESKTOP, true],
        ["en", VIEWPORTS.DESKTOP, true],
        ["zh", VIEWPORTS.COMPACT, false],
      ]) {
        const label = `${lang} ${viewport.width}x${viewport.height}`;
        await server.testSetState({ language: lang, ui_theme: "light" });
        const page = await openDashboard(browser, server, { viewport, colorScheme: "light" });
        try {
          await gotoTab(page, "rhythm");
          await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
          await page.waitFor('document.getElementById("focusDetailsSummary").textContent.trim() !== "—"');
          await page.waitFor('document.getElementById("breakDetailsSummary").textContent.trim() !== "—"');

          const m = await page.evaluate(`(() => {
            const rect = (el) => el.getBoundingClientRect();
            const cardMetrics = (id) => {
              const card = document.getElementById(id);
              const cr = rect(card);
              const children = [...card.children].filter((el) => {
                const st = getComputedStyle(el);
                return !el.hidden && st.display !== "none" && st.visibility !== "hidden" && rect(el).height > 0;
              });
              const lastRect = rect(children[children.length - 1]);
              const main = card.querySelector(".wellness-main");
              const rules = card.querySelector(".wellness-rules");
              return {
                width: cr.width,
                left: cr.left,
                bottomGap: cr.bottom - lastRect.bottom,
                detailsCount: card.querySelectorAll("details").length,
                main: main ? { left: rect(main).left, right: rect(main).right, bottom: rect(main).bottom, top: rect(main).top } : null,
                rules: rules ? { left: rect(rules).left, top: rect(rules).top } : null,
              };
            };
            const num = document.getElementById("focusCustomMinInput");
            return {
              focus: cardMetrics("focusMainCard"),
              brk: cardMetrics("breakMainCard"),
              rhythmWidth: rect(document.getElementById("rhythmMainCard")).width,
              rhythmLeft: rect(document.getElementById("rhythmMainCard")).left,
              numAppearance: getComputedStyle(num).appearance || getComputedStyle(num).webkitAppearance,
            };
          })()`);

          for (const [name, c] of [["focusMainCard", m.focus], ["breakMainCard", m.brk]]) {
            assert.ok(Math.abs(c.width - m.rhythmWidth) <= 2, `${label}: ${name} width ${c.width} != rhythmMainCard ${m.rhythmWidth}`);
            assert.ok(Math.abs(c.left - m.rhythmLeft) <= 2, `${label}: ${name} is not aligned with rhythmMainCard`);
            assert.equal(c.detailsCount, 0, `${label}: ${name} should not contain collapsible <details>`);
            assert.ok(c.bottomGap <= 28, `${label}: ${name} stretched blank bottomGap=${c.bottomGap}`);
            assert.ok(c.main && c.rules, `${label}: ${name} must have .wellness-main and .wellness-rules`);
            if (expectSplit) {
              assert.ok(c.rules.left >= c.main.right, `${label}: ${name} rules column should sit to the right of main controls`);
            } else {
              assert.ok(c.rules.top >= c.main.bottom - 1, `${label}: ${name} rules should stack below main controls on compact width`);
            }
          }
          assert.equal(m.numAppearance, "textfield", `${label}: #focusCustomMinInput native spin arrows should be hidden`);

          await assertNoHorizontalOverflow(page, `T3-21 ${label}`);
          await assertNoTextClipping(page, `T3-21 ${label}`);
          await assertI18nIntegrity(page, lang, `T3-21 ${label}`);
          page.assertZeroErrors(`T3-21 ${label}`);
        } finally {
          await page.close();
        }
      }
    });
  },
);
