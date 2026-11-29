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
      it(`${tid}: Popover (328x504) layout, clipping, and i18n integrity for ${lang}/${theme}`, async () => {
        await server.testSetState({ language: lang, ui_theme: theme });
        const page = await openPopover(browser, server, {
          viewport: VIEWPORTS.POPOVER,
          colorScheme: theme,
        });
        try {
          assert.equal(
            await page.evaluate(`document.documentElement.getAttribute("data-theme")`),
            theme,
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
      it(`${tid}: Dashboard Desktop (956x784) all 5 tabs + open drawer for ${lang}/${theme}`, async () => {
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

          for (const tab of ["lighting", "rhythm", "proximity", "devices", "settings"]) {
            await page.click(`.nav-btn[data-tab="${tab}"]`);
            await page.waitFor(`document.getElementById("tab-${tab}").classList.contains("active")`);
            await assertI18nIntegrity(page, lang, `${tid} ${tab}`);
            await assertNoHorizontalOverflow(page, `${tid} ${tab}`);
            await assertNoTextClipping(page, `${tid} ${tab}`);
            await assertDragStripClearance(page, `${tid} ${tab}`);
          }

          // Check #rhythmCurveSvg & #displayCurveSvg non-zero boxes
          await page.click('.nav-btn[data-tab="rhythm"]');
          const rhyBox = await page.evaluate(
            `(() => { const r = document.getElementById("rhythmCurveSvg").getBoundingClientRect(); return { width: r.width, height: r.height }; })()`,
          );
          assert.ok(rhyBox.width > 100 && rhyBox.height > 40);

          // Open #autoRulesDrawer on lighting tab and check overflow + SVG
          await page.click('.nav-btn[data-tab="lighting"]');
          await page.click("#openAutoDrawerBtn");
          await page.waitFor('!document.getElementById("autoRulesDrawer").hidden');
          await assertI18nIntegrity(page, lang, `${tid} drawer`);
          await assertNoHorizontalOverflow(page, `${tid} drawer`);
          const lampSvgBox = await page.evaluate(
            `(() => { const r = document.getElementById("lampCurveSvg").getBoundingClientRect(); return { width: r.width, height: r.height }; })()`,
          );
          assert.ok(lampSvgBox.width > 100 && lampSvgBox.height > 40);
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

          for (const tab of ["lighting", "rhythm", "proximity", "devices", "settings"]) {
            await page.click(`.nav-btn[data-tab="${tab}"]`);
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

        await dash.click('.nav-btn[data-tab="settings"]');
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

    it("T3-15: Popover <-> Dashboard Focus Timer sync (M1 userPickedFocusMin reset + live running sync)", async () => {
      const pop = await openPopover(browser, server);
      const dash = await openDashboard(browser, server);
      try {
        // Pick 45m in Popover -> Dashboard sees default_minutes = 45
        await pop.click('#popFocusDurChips [data-fmin="45"]');
        await pop.waitFor('!window.LumiClient.isBusy()');
        await dash.click('.nav-btn[data-tab="rhythm"]');
        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor(
          'document.querySelector(\'#focusPresetRow [data-focus-min="45"]\').classList.contains("active")',
        );

        // Start Focus in Dashboard -> Popover sees running clock
        await dash.click("#focusStartBtn");
        await dash.waitFor('!document.getElementById("focusPauseBtn").hidden');
        await pop.evaluate(`window.__lbRefresh()`);
        await pop.waitFor('!document.getElementById("popFocusClock").hidden');

        // Stop Focus in Popover; under M1, selecting 25m in Dashboard reflects back to Popover even after prior pick
        await pop.click("#popFocusStopBtn");
        await pop.waitFor('document.getElementById("popFocusClock").hidden');
        if (INCLUDE_M1) {
          await dash.evaluate(`window.__lbRefresh()`);
          await dash.waitFor('!document.getElementById("focusStartBtn").hidden');
          await dash.click('#focusPresetRow [data-focus-min="25"]');
          await dash.waitFor('!window.LumiClient.isBusy()');
          await pop.evaluate(`window.__lbRefresh()`);
          await pop.waitFor(
            'document.querySelector(\'#popFocusDurChips [data-fmin="25"]\').classList.contains("active")',
          );
        }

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
        await pop.click("#popSceneWork");
        await pop.waitFor('document.getElementById("popSceneWork").classList.contains("active")');

        await dash.evaluate(`window.__lbRefresh()`);
        await dash.waitFor('document.getElementById("sceneWorkBtn").classList.contains("active")');
        assert.equal(
          await dash.evaluate(`document.getElementById("lampBrightSlider").value`),
          "80",
        );

        await dash.click("#lampRestoreAutoBtn, #lampManualChip button, #lampManualChip");
        // Click restore auto button in lamp card
        await dash.evaluate(`(() => {
          const btn = document.querySelector('#primaryLightCard button[data-i18n="restore_auto_btn"]');
          if (btn) btn.click();
        })()`);
        await dash.waitFor('!window.LumiClient.isBusy()');
        await pop.evaluate(`window.__lbRefresh()`);
        await pop.waitFor('!document.getElementById("popSceneWork").classList.contains("active")');

        pop.assertZeroErrors("T3-16 pop");
        dash.assertZeroErrors("T3-16 dash");
      } finally {
        await pop.close();
        await dash.close();
      }
    });

    it("T3-17: Popover #moreRulesBtn -> Dashboard #autoRulesDrawer deep-link flow", async () => {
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
        await dash.waitFor('!document.getElementById("autoRulesDrawer").hidden');
        assert.equal(
          await dash.evaluate(`document.getElementById("tab-lighting").classList.contains("active")`),
          true,
        );
        dash.assertZeroErrors("T3-17 dash");
      } finally {
        await dash.close();
      }
    });

    it("T3-18: Popover #popWirelessMoreBtn -> Dashboard #wirelessSection deep-link flow", async () => {
      const pop = await openPopover(browser, server);
      try {
        await pop.click("#popWirelessMoreBtn");
        await sleep(100);
        const st = await server.apiGet("/api/state");
        assert.equal(st.data.pending_dashboard_tab, "wireless");
        pop.assertZeroErrors("T3-18 pop");
      } finally {
        await pop.close();
      }

      const dash = await openDashboard(browser, server);
      try {
        await dash.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        dash.assertZeroErrors("T3-18 dash");
      } finally {
        await dash.close();
      }
    });

    it("T3-19: Secondary <details> collapsibles retain open state across sidebar tab switches", async () => {
      const page = await openDashboard(browser, server);
      try {
        await page.click('.nav-btn[data-tab="proximity"]');
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#bleStage1");

        await page.click('.nav-btn[data-tab="devices"]');
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#dispMinRange");
        await ensureDetailsOpenFor(page, "#wirelessHudSwitch");

        await page.click('.nav-btn[data-tab="lighting"]');
        await page.waitFor('document.getElementById("tab-lighting").classList.contains("active")');

        await page.click('.nav-btn[data-tab="proximity"]');
        assert.equal(
          await page.evaluate(`document.getElementById("bleAdvancedDetails").open`),
          true,
        );
        await page.click('.nav-btn[data-tab="devices"]');
        const devOpen = await page.evaluate(
          `document.querySelector("#dispMinRange").closest("details").open && document.querySelector("#wirelessHudSwitch").closest("details").open`,
        );
        assert.equal(devOpen, true);
        page.assertZeroErrors("T3-19");
      } finally {
        await page.close();
      }
    });

    it("T3-20: Popover ?embed=1 (html.is-embed) renders translucent contrast scrims in light and dark", async () => {
      for (const theme of ["light", "dark"]) {
        await server.testSetState({ ui_theme: theme });
        const page = await openPopover(browser, server, { embed: true, colorScheme: theme });
        try {
          const info = await page.evaluate(`(() => {
            const isEmbed = document.documentElement.classList.contains("is-embed");
            const dataTheme = document.documentElement.getAttribute("data-theme");
            const bodyBg = getComputedStyle(document.body).backgroundColor;
            const rootBg = getComputedStyle(document.getElementById("popRoot")).backgroundColor;
            const cardBg = getComputedStyle(document.getElementById("popLampCard")).backgroundColor;
            return { isEmbed, dataTheme, bodyBg, rootBg, cardBg };
          })()`);
          assert.equal(info.isEmbed, true);
          assert.equal(info.dataTheme, theme);
          const bodyAlpha = parseAlpha(info.bodyBg);
          assert.ok(bodyAlpha < 1, `Expected translucent embed body background in ${theme}, got ${info.bodyBg}`);
          if (INCLUDE_M1 && theme === "light") {
            const cardAlpha = parseAlpha(info.cardBg);
            assert.ok(
              cardAlpha >= 0.4,
              `Expected light embed card tint alpha >= 0.40 under M1, got ${info.cardBg}`,
            );
          }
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
          await page.click('.nav-btn[data-tab="rhythm"]');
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
