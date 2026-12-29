import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import { MockUIServer } from "./server_harness.mjs";
import { CdpBrowser, checkChromeAvailability } from "./cdp_client.mjs";
import {
  VIEWPORTS,
  DASHBOARD_TABS,
  SECONDARY_MENU_IDS,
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

async function assertModuleSegContainment(page, expectedMod, label) {
  await page.waitFor(
    `document.getElementById("appWindow")?.getAttribute("data-module") === ${JSON.stringify(expectedMod)} && (document.querySelector(".module-seg-thumb")?.getAnimations?.() || []).every((a) => a.playState === "finished")`,
    { timeoutMs: 3000, label: `moduleSeg thumb settled (${expectedMod})` },
  );
  const geom = await page.evaluate(`(() => {
    const pick = (el) => {
      const r = el.getBoundingClientRect();
      return { left: r.left, right: r.right, top: r.top, bottom: r.bottom, width: r.width, height: r.height };
    };
    const thumb = document.querySelector(".module-seg-thumb");
    const glowBtn = document.querySelector('.module-seg-btn[data-module="glow"]');
    const guardBtn = document.querySelector('.module-seg-btn[data-module="guard"]');
    const activeBtn = ${JSON.stringify(expectedMod)} === "guard" ? guardBtn : glowBtn;
    const inactiveBtn = ${JSON.stringify(expectedMod)} === "guard" ? glowBtn : guardBtn;
    return {
      thumb: pick(thumb),
      glowBtn: pick(glowBtn),
      guardBtn: pick(guardBtn),
      activeBtn: pick(activeBtn),
      dot: pick(activeBtn.querySelector(".module-dot")),
      label: pick(activeBtn.querySelector("[data-i18n]")),
      inactiveDot: pick(inactiveBtn.querySelector(".module-dot")),
      inactiveLabel: pick(inactiveBtn.querySelector("[data-i18n]")),
      navHeights: [...document.querySelectorAll(".nav-btn")]
        .filter((b) => !b.hidden)
        .map((b) => ({ id: b.id, height: b.getBoundingClientRect().height })),
      daemonHeight: document.getElementById("daemonStatusPill").getBoundingClientRect().height,
    };
  })()`);

  assert.ok(
    Math.abs(geom.glowBtn.width - geom.guardBtn.width) <= 1,
    `${label}: #moduleSeg columns must be equal 50%/50% width, got glow=${geom.glowBtn.width} guard=${geom.guardBtn.width}`,
  );
  assert.ok(
    Math.abs(geom.activeBtn.left - geom.thumb.left) <= 1 &&
      Math.abs(geom.activeBtn.right - geom.thumb.right) <= 1,
    `${label}: active .module-seg-btn[${expectedMod}] track (${geom.activeBtn.left}..${geom.activeBtn.right}) must align with .module-seg-thumb (${geom.thumb.left}..${geom.thumb.right})`,
  );
  assert.ok(
    geom.dot.left >= geom.thumb.left + 4 && geom.label.right <= geom.thumb.right - 4,
    `${label}: .module-seg-btn[${expectedMod}] dot/label (${geom.dot.left}..${geom.label.right}) must sit inside .module-seg-thumb (${geom.thumb.left}..${geom.thumb.right}) with >=4px horizontal padding`,
  );
  if (expectedMod === "glow") {
    assert.ok(
      geom.inactiveDot.left >= geom.thumb.right + 4,
      `${label}: inactive guard dot (${geom.inactiveDot.left}) encroaches on glow thumb (${geom.thumb.right})`,
    );
  } else {
    assert.ok(
      geom.inactiveLabel.right <= geom.thumb.left - 4,
      `${label}: inactive glow label (${geom.inactiveLabel.right}) encroaches on guard thumb (${geom.thumb.left})`,
    );
  }
  for (const nav of geom.navHeights) {
    assert.ok(nav.height <= 44, `${label}: sidebar ${nav.id} wrapped onto multiple lines (height=${nav.height})`);
  }
  assert.ok(geom.daemonHeight <= 32, `${label}: #daemonStatusPill wrapped onto multiple lines (height=${geom.daemonHeight})`);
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
          update: { state: "ready", latest_version: "2.2.0", can_install: true },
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
      it(`${tid}: Dashboard Desktop (956x784) all 5 tabs for ${lang}/${theme}`, async () => {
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

          for (const tab of DASHBOARD_TABS) {
            await gotoTab(page, tab);
            await page.waitFor(`document.getElementById("tab-${tab}").classList.contains("active")`);
            if (tab === "lighting") {
              await assertModuleSegContainment(page, "glow", `${tid} ${tab} glow`);
            } else if (tab === "proximity") {
              await assertModuleSegContainment(page, "guard", `${tid} ${tab} guard`);
            }
            await assertI18nIntegrity(page, lang, `${tid} ${tab}`);
            await assertNoHorizontalOverflow(page, `${tid} ${tab}`);
            await assertNoTextClipping(page, `${tid} ${tab}`);
            await assertDragStripClearance(page, `${tid} ${tab}`);
          }

          // Check #rhythmCurveSvg non-zero box on #tab-rhythm while secondary menus stay collapsed
          await gotoTab(page, "rhythm");
          const rhyBox = await page.evaluate(
            `(() => { const r = document.getElementById("rhythmCurveSvg").getBoundingClientRect(); return { width: r.width, height: r.height }; })()`,
          );
          assert.ok(rhyBox.width > 100 && rhyBox.height > 40);

          // Check #lampCurveSvg & #displayCurveSvg non-zero boxes when opening #curveSection on #tab-devices
          await gotoTab(page, "devices");
          assert.equal(await page.evaluate(`document.getElementById("curveSection").open`), false);
          await ensureDetailsOpenFor(page, "#lampCurveSvg");
          const curveBoxes = await page.evaluate(`(() => {
            const lr = document.getElementById("lampCurveSvg").getBoundingClientRect();
            const dr = document.getElementById("displayCurveSvg").getBoundingClientRect();
            return { lw: lr.width, lh: lr.height, dw: dr.width, dh: dr.height };
          })()`);
          assert.ok(curveBoxes.lw > 100 && curveBoxes.lh > 40);
          assert.ok(curveBoxes.dw > 100 && curveBoxes.dh > 40);
          await assertI18nIntegrity(page, lang, `${tid} devices curves open`);
          await assertNoHorizontalOverflow(page, `${tid} devices curves open`);
          await assertNoTextClipping(page, `${tid} devices curves open`);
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

          for (const tab of DASHBOARD_TABS) {
            await gotoTab(page, tab);
            await page.waitFor(`document.getElementById("tab-${tab}").classList.contains("active")`);
            if (tab === "lighting") {
              await assertModuleSegContainment(page, "glow", `${tid} ${tab} glow`);
            } else if (tab === "proximity") {
              await assertModuleSegContainment(page, "guard", `${tid} ${tab} guard`);
            }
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

    it("T3-19: Secondary <details> menus start collapsed by default and retain user-expanded state across module/tab switches", async () => {
      const page = await openDashboard(browser, server);
      try {
        // Fresh open: all 11 secondary menus start collapsed
        const initiallyOpen = await page.evaluate(
          `${JSON.stringify(SECONDARY_MENU_IDS)}.filter((id) => document.getElementById(id)?.open !== false)`,
        );
        assert.deepEqual(initiallyOpen, [], `Expected all secondary menus collapsed initially, got open: ${initiallyOpen.join(", ")}`);

        await gotoTab(page, "rhythm");
        await page.waitFor('document.getElementById("tab-rhythm").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#focusLightSwitch");
        await ensureDetailsOpenFor(page, "#rhythmMorningCtRange");

        await gotoTab(page, "devices");
        await page.waitFor('document.getElementById("tab-devices").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#lampCurveSvg");

        await gotoTab(page, "proximity");
        await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
        await ensureDetailsOpenFor(page, "#bleUnlockRssiRange");
        assert.equal(
          await page.evaluate(`document.getElementById("bleAdvancedDetails").tagName`),
          "DIV",
        );

        // Switch across tabs and modules, then verify opened menus stayed open while untouched siblings stayed closed
        await gotoTab(page, "lighting");
        await gotoTab(page, "rhythm");
        assert.equal(await page.evaluate(`document.getElementById("focusSecMenu").open`), true);
        assert.equal(await page.evaluate(`document.getElementById("rhythmStagesDetails").open`), true);
        assert.equal(await page.evaluate(`document.getElementById("breakSecMenu").open`), false);

        await gotoTab(page, "devices");
        assert.equal(await page.evaluate(`document.getElementById("curveSection").open`), true);
        assert.equal(await page.evaluate(`document.getElementById("advRulesMenu").open`), false);
        assert.equal(await page.evaluate(`document.getElementById("mijiaDiagMenu").open`), false);

        await gotoTab(page, "proximity");
        assert.equal(await page.evaluate(`document.getElementById("bleDiagDetails").open`), true);
        assert.equal(await page.evaluate(`document.getElementById("bleMoreActionsMenu").open`), false);
        assert.equal(await page.evaluate(`document.getElementById("bleAdvTimingMenu").open`), false);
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

    it("T3-21: Single-column #tab-rhythm and single-page #tab-proximity keep full-width aligned cards with collapsed secondary menus and zero wrapped titles", async () => {
      for (const [lang, viewport] of [
        ["zh", VIEWPORTS.DESKTOP],
        ["en", VIEWPORTS.DESKTOP],
        ["zh", VIEWPORTS.COMPACT],
        ["en", VIEWPORTS.COMPACT],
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
            const cardMetrics = (id, secId) => {
              const card = document.getElementById(id);
              const sec = document.getElementById(secId);
              const cr = rect(card);
              const children = [...card.children].filter((el) => {
                const st = getComputedStyle(el);
                return !el.hidden && st.display !== "none" && st.visibility !== "hidden" && rect(el).height > 0;
              });
              const lastRect = rect(children[children.length - 1]);
              return {
                width: cr.width,
                left: cr.left,
                bottomGap: cr.bottom - lastRect.bottom,
                secCollapsed: Boolean(sec) && sec.tagName === "DETAILS" && sec.open === false,
                noLegacySplit: !card.querySelector(".wellness-main") && !card.querySelector(".wellness-rules"),
              };
            };
            const hero = document.querySelector(".focus-hero-box");
            const hr = rect(hero);
            const presetRow = document.getElementById("focusPresetRow");
            const pr = rect(presetRow);
            const presetChildren = [...presetRow.children].map((el) => {
              const r = rect(el);
              return { text: (el.textContent || el.placeholder || "").trim(), left: r.left, right: r.right };
            });
            const num = document.getElementById("focusCustomMinInput");
            return {
              focus: cardMetrics("focusMainCard", "focusSecMenu"),
              brk: cardMetrics("breakMainCard", "breakSecMenu"),
              rhy: cardMetrics("rhythmMainCard", "rhythmStagesDetails"),
              rhythmWidth: rect(document.getElementById("rhythmMainCard")).width,
              rhythmLeft: rect(document.getElementById("rhythmMainCard")).left,
              numAppearance: getComputedStyle(num).appearance || getComputedStyle(num).webkitAppearance,
              heroLeft: hr.left,
              heroRight: hr.right,
              heroClientWidth: hero.clientWidth,
              heroScrollWidth: hero.scrollWidth,
              presetScrollWidth: presetRow.scrollWidth,
              presetLeft: pr.left,
              presetRight: pr.right,
              presetChildren,
            };
          })()`);

          assert.ok(
            m.heroScrollWidth <= m.heroClientWidth + 1 && m.presetScrollWidth <= m.heroClientWidth + 1,
            `${label}: #focusPresetRow overflows .focus-hero-box (${JSON.stringify({ heroClientWidth: m.heroClientWidth, heroScrollWidth: m.heroScrollWidth, presetScrollWidth: m.presetScrollWidth })})`,
          );
          for (const ch of m.presetChildren) {
            assert.ok(
              ch.left >= m.heroLeft + 4 && ch.right <= m.heroRight - 4,
              `${label}: focus preset item "${ch.text}" overflows .focus-hero-box borders (${ch.left}..${ch.right} vs ${m.heroLeft}..${m.heroRight})`,
            );
          }

          for (const [name, c] of [["focusMainCard", m.focus], ["breakMainCard", m.brk], ["rhythmMainCard", m.rhy]]) {
            assert.ok(Math.abs(c.width - m.rhythmWidth) <= 2, `${label}: ${name} width ${c.width} != rhythmMainCard ${m.rhythmWidth}`);
            assert.ok(Math.abs(c.left - m.rhythmLeft) <= 2, `${label}: ${name} is not aligned with rhythmMainCard`);
            assert.equal(c.secCollapsed, true, `${label}: ${name} secondary menu must be collapsed by default`);
            assert.equal(c.noLegacySplit, true, `${label}: ${name} should be clean single-column (no .wellness-rules)`);
            assert.ok(c.bottomGap <= 28, `${label}: ${name} stretched blank bottomGap=${c.bottomGap}`);
          }
          assert.equal(m.numAppearance, "textfield", `${label}: #focusCustomMinInput native spin arrows should be hidden`);

          await assertNoHorizontalOverflow(page, `T3-21 rhythm ${label}`);
          await assertNoTextClipping(page, `T3-21 rhythm ${label}`);
          await assertI18nIntegrity(page, lang, `T3-21 rhythm ${label}`);

          // Also verify single-page #tab-proximity full-width balanced alignment & 4 single-line core switch titles
          await gotoTab(page, "proximity");
          await page.waitFor('document.getElementById("tab-proximity").classList.contains("active")');
          const prox = await page.evaluate(`(() => {
            const rect = (el) => el.getBoundingClientRect();
            const cards = ["bleDeviceCard", "bleActionRows", "bleAuthCard", "bleDiagDetails"].map((id) => {
              const r = rect(document.getElementById(id));
              return { id, left: r.left, width: r.width, height: r.height };
            });
            const coreRows = [...document.querySelectorAll("#bleActionRows > .rule-rows > .rule-row")];
            const wrappedTitles = coreRows
              .map((row) => row.querySelector(".rule-title"))
              .filter((t) => t && rect(t).height > 28)
              .map((t) => t.textContent.trim());
            return {
              cards,
              coreRowCount: coreRows.length,
              wrappedTitles,
              allSecCollapsed: ["bleBackupMenu", "bleMoreActionsMenu", "bleAuthCard", "bleDiagDetails"].every(
                (id) => document.getElementById(id)?.open === false,
              ),
            };
          })()`);
          assert.equal(prox.coreRowCount, 4, `${label}: Expected 4 core switches on #bleActionRows`);
          assert.deepEqual(prox.wrappedTitles, [], `${label}: Core BLE switch titles wrapped onto multiple lines: ${prox.wrappedTitles.join(", ")}`);
          assert.equal(prox.allSecCollapsed, true, `${label}: Expected all 4 proximity secondary menus collapsed`);
          const baseCard = prox.cards[0];
          for (const c of prox.cards) {
            assert.ok(Math.abs(c.width - baseCard.width) <= 2 && Math.abs(c.left - baseCard.left) <= 2, `${label}: ${c.id} misaligned with #bleDeviceCard`);
          }

          await assertNoHorizontalOverflow(page, `T3-21 proximity ${label}`);
          await assertNoTextClipping(page, `T3-21 proximity ${label}`);
          await assertI18nIntegrity(page, lang, `T3-21 proximity ${label}`);
          page.assertZeroErrors(`T3-21 ${label}`);
        } finally {
          await page.close();
        }
      }
    });
  },
);
