import assert from "node:assert/strict";

export const VIEWPORTS = {
  POPOVER: { width: 328, height: 504, deviceScaleFactor: 2 },
  DESKTOP: { width: 956, height: 784, deviceScaleFactor: 2 },
  COMPACT: { width: 760, height: 620, deviceScaleFactor: 2 },
};

export const DASHBOARD_TABS = ["lighting", "rhythm", "devices", "proximity", "settings"];

export const SECONDARY_MENU_IDS = [
  "focusSecMenu",
  "breakSecMenu",
  "rhythmStagesDetails",
  "mijiaDiagMenu",
  "advRulesMenu",
  "curveSection",
  "bleBackupMenu",
  "bleMoreActionsMenu",
  "bleAuthCard",
  "bleDiagDetails",
  "bleAdvTimingMenu",
];

export const PRUNED_UI_IDS = [
  "navBtnProximityAdv",
  "tab-proximityAdv",
  "bleUnlockModeSeg",
  "bleLockMethodSeg",
  "bleScanMinChips",
  "bleNotifyLockSwitch",
  "bleAwayLockGuardSwitch",
  "bleAwayLockGuardIntervalChips",
  "bleEventScriptSwitch",
  "lampModeDetails",
  "lampModeGrid",
  "displayGammaSwitch",
  "displayBrightSlider",
  "displayAutoSwitch",
  "displayRestoreBtn",
  "breakNaturalResetChips",
  "cueGlowCard",
  "systemStatusPills",
];

export const INCLUDE_M1 =
  process.env.E2E_INCLUDE_M1 === "1" || process.env.E2E_STRICT_M1 === "1";

export function sleep(ms) {
  return new Promise((resolve) => setTimeout(resolve, ms));
}

export async function openDashboard(
  browser,
  server,
  { viewport = VIEWPORTS.DESKTOP, colorScheme = "light", queryTab = null, isolated = true, keepSplash = false } = {},
) {
  const page = await browser.newPage({
    width: viewport.width,
    height: viewport.height,
    deviceScaleFactor: viewport.deviceScaleFactor || 2,
    colorScheme,
    isolated,
  });
  const targetUrl = queryTab
    ? `${server.baseUrl}/?token=${server.token}&tab=${encodeURIComponent(queryTab)}`
    : server.url;
  await page.goto(targetUrl, {
    waitForSelector: "#lampTitle",
    readyExpr:
      'typeof window.__lbSelectTab === "function" && (document.getElementById("lampTitle")?.textContent?.trim() || "").length > 0 && document.documentElement.hasAttribute("data-theme")',
  });
  if (!keepSplash) await dismissSplash(page);
  return page;
}

/* v1.8 双板块：侧边栏只显示当前板块的页面；目标页在另一板块时先点分段切换 */
export async function gotoTab(page, tab) {
  const sel = `.nav-btn[data-tab="${tab}"]`;
  const info = await page.evaluate(`(() => {
    const b = document.querySelector(${JSON.stringify(sel)});
    return b ? { hidden: b.hidden, module: b.getAttribute("data-module") || "" } : null;
  })()`);
  if (info && info.hidden && info.module) {
    await page.click(`.module-seg-btn[data-module="${info.module}"]`);
    await page.waitFor(`!document.querySelector(${JSON.stringify(sel)}).hidden`, { timeoutMs: 4000 });
  }
  await page.click(sel);
}

/* 不带 ?tab= 打开时会先显示「光感 / 随身」分屏首页；功能测试直接进入桌面页 */
export async function dismissSplash(page) {
  await page.evaluate(`(() => {
    const sp = document.getElementById("moduleSplash");
    if (sp && !sp.hidden && typeof window.__lbSelectTab === "function") window.__lbSelectTab("lighting");
    return true;
  })()`);
}

export async function openPopover(
  browser,
  server,
  { embed = false, viewport = VIEWPORTS.POPOVER, colorScheme = "light", isolated = true } = {},
) {
  const page = await browser.newPage({
    width: viewport.width,
    height: viewport.height,
    deviceScaleFactor: viewport.deviceScaleFactor || 2,
    colorScheme,
    isolated,
  });
  const targetUrl = embed
    ? server.popoverUrl
    : `${server.baseUrl}/popover?token=${server.token}`;
  await page.goto(targetUrl, {
    waitForSelector: "#popLampCard",
    readyExpr:
      'typeof window.__lbRefresh === "function" && document.documentElement.classList.contains("is-ready") && document.documentElement.hasAttribute("data-theme")',
  });
  return page;
}

export async function ensureDetailsOpenFor(page, selector) {
  return page.evaluate(`(async () => {
    const el = document.querySelector(${JSON.stringify(selector)});
    if (!el) return { found: false, opened: 0 };
    let cur = el.closest("details");
    let opened = 0;
    while (cur) {
      if (!cur.open) {
        cur.open = true;
        opened += 1;
      }
      cur = cur.parentElement ? cur.parentElement.closest("details") : null;
    }
    if (opened > 0) {
      await new Promise((resolve) => setTimeout(resolve, 20));
    }
    return { found: true, opened };
  })()`);
}

export async function assertNoHorizontalOverflow(page, label = "view") {
  const res = await page.evaluate(`(() => {
    const doc = document.documentElement;
    const issues = [];
    if (doc.scrollWidth > doc.clientWidth + 1) {
      issues.push(\`document scrollWidth=\${doc.scrollWidth} > clientWidth=\${doc.clientWidth}\`);
    }
    for (const sel of [".workspace", "#popRoot"]) {
      const el = document.querySelector(sel);
      if (!el) continue;
      const st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || el.closest("[hidden]")) continue;
      if (el.clientWidth > 0 && el.scrollWidth > el.clientWidth + 2) {
        issues.push(\`\${sel} scrollWidth=\${el.scrollWidth} > clientWidth=\${el.clientWidth}\`);
      }
    }
    return issues;
  })()`);
  assert.deepEqual(res, [], `Horizontal overflow on ${label}: ${res.join("; ")}`);
}

export async function assertNoTextClipping(page, label = "view") {
  const issues = await page.evaluate(`(() => {
    const selectors = [
      "button",
      ".nav-btn",
      ".auto-pill-btn",
      ".pop-pill",
      ".pop-blk-title-btn",
      ".pop-power-btn",
      ".pop-update-btn",
      ".pop-menu-item",
      ".scene-btn",
      ".chip-btn",
      ".seg-btn",
      ".rule-title",
      ".card-title",
      ".sec-menu-title",
      ...(window.innerWidth >= 820 ? [".sec-menu-meta"] : []),
      "h1",
    ];
    const problems = [];
    const seen = new Set();
    for (const sel of selectors) {
      for (const el of document.querySelectorAll(sel)) {
        if (seen.has(el)) continue;
        seen.add(el);
        const st = getComputedStyle(el);
        if (st.display === "none" || st.visibility === "hidden") continue;
        if (el.closest("[hidden]")) continue;
        const tab = el.closest(".tab-panel");
        if (tab && !tab.classList.contains("active")) continue;
        const r = el.getBoundingClientRect();
        if (r.width === 0 || r.height === 0) continue;
        if (el.scrollWidth > el.clientWidth + 3) {
          problems.push(\`\${el.id || el.className}: scrollWidth=\${el.scrollWidth} > clientWidth=\${el.clientWidth} ("\${el.textContent.trim().slice(0, 30)}")\`);
        }
        if (st.overflowY === "hidden" && el.scrollHeight > el.clientHeight + 3) {
          problems.push(\`\${el.id || el.className}: scrollHeight=\${el.scrollHeight} > clientHeight=\${el.clientHeight} ("\${el.textContent.trim().slice(0, 30)}")\`);
        }
      }
    }
    return problems;
  })()`);
  assert.deepEqual(issues, [], `Text clipping on ${label}: ${issues.join("; ")}`);
}

export async function assertI18nIntegrity(page, expectedLang, label = "view") {
  const result = await page.evaluate(`(() => {
    const htmlLang = document.documentElement.lang;
    const expectedHtmlLang = ${JSON.stringify(expectedLang === "en" ? "en" : "zh-CN")};
    const errors = [];
    if (htmlLang !== expectedHtmlLang) {
      errors.push(\`html.lang=\${htmlLang} !== \${expectedHtmlLang}\`);
    }
    const rawKeyRe = /^[a-z]+_[a-z0-9_]+$/;
    const inlineRawKeyRe = /\\b[a-z]+_[a-z0-9]+_[a-z0-9_]+\\b/;
    const cjkRe = /[\\u4e00-\\u9fff]/;
    const fixtureAllowlist = [
      "米家屏幕挂灯 1S",
      "米家台灯 1S",
      "书桌台灯",
      "卧室台灯",
      "书桌灯光组",
      "客厅吸顶灯",
      "书房插座",
      "桌面智能插座",
      "智能插座",
      "氛围背光",
      "书房桌面",
      "电脑模式",
      "温馨模式",
      "休闲模式",
      "办公模式",
      "书房",
      "客厅",
    ];
    const stripFixtures = (s) => {
      let out = s;
      for (const f of fixtureAllowlist) {
        if (out.includes(f)) out = out.split(f).join("");
      }
      return out;
    };
    const isVisibleInActiveScope = (el) => {
      const st = getComputedStyle(el);
      if (st.display === "none" || st.visibility === "hidden" || el.closest("[hidden]")) return false;
      const tab = el.closest(".tab-panel");
      if (tab && !tab.classList.contains("active")) return false;
      return true;
    };

    for (const el of document.querySelectorAll("[data-i18n]")) {
      if (!isVisibleInActiveScope(el)) continue;
      const txt = (el.textContent || "").trim();
      const key = el.getAttribute("data-i18n");
      if (!txt) {
        errors.push(\`empty [data-i18n="\${key}"]\`);
        continue;
      }
      if (rawKeyRe.test(txt)) {
        errors.push(\`raw i18n key displayed: \${txt}\`);
      }
      if (${JSON.stringify(expectedLang)} === "en") {
        const allowZh = el.id === "moreLangBtn" || el.getAttribute("data-lang") === "zh";
        if (!allowZh && cjkRe.test(txt)) {
          errors.push(\`stray CJK in en mode for [data-i18n="\${key}"]: "\${txt}"\`);
        }
      }
    }

    for (const [attrSel, attrName] of [
      ["[data-i18n-placeholder]", "placeholder"],
      ["[data-i18n-title]", "title"],
    ]) {
      for (const el of document.querySelectorAll(attrSel)) {
        if (!isVisibleInActiveScope(el)) continue;
        const val = (el.getAttribute(attrName) || "").trim();
        const key = el.getAttribute(attrName === "placeholder" ? "data-i18n-placeholder" : "data-i18n-title");
        if (!val) {
          errors.push(\`empty \${attrSel}="\${key}"\`);
          continue;
        }
        if (rawKeyRe.test(val) || inlineRawKeyRe.test(val)) {
          errors.push(\`raw i18n key in \${attrName} for "\${key}": \${val}\`);
        }
        if (${JSON.stringify(expectedLang)} === "en" && cjkRe.test(val)) {
          errors.push(\`stray CJK in en mode for \${attrSel}="\${key}": "\${val}"\`);
        }
      }
    }

    const dynamicSpecs = [
      { sel: ".rule-desc", allowFixtures: false },
      { sel: ".card-sub", allowFixtures: true },
      { sel: "#lampRangeSummary", allowFixtures: false },
      { sel: "#alsGateDesc", allowFixtures: false },
      { sel: "#focusStatsLine", allowFixtures: false },
      { sel: "#breakStatusSummary", allowFixtures: false },
      { sel: "#rhythmNowSub", allowFixtures: false },
      { sel: "#bleSelectedName", allowFixtures: true },
      { sel: "#popGuardSub", allowFixtures: true },
      { sel: ".light-group-card", allowFixtures: true },
      { sel: ".sec-menu-meta", allowFixtures: true },
    ];
    for (const spec of dynamicSpecs) {
      for (const el of document.querySelectorAll(spec.sel)) {
        if (!isVisibleInActiveScope(el)) continue;
        const txt = (el.textContent || "").trim();
        if (!txt) continue;
        if (rawKeyRe.test(txt) || inlineRawKeyRe.test(txt)) {
          errors.push(\`raw i18n key in dynamic \${spec.sel} (\${el.id || el.className}): \${txt}\`);
        }
        if (${JSON.stringify(expectedLang)} === "en") {
          const checkTxt = spec.allowFixtures ? stripFixtures(txt) : txt;
          if (cjkRe.test(checkTxt)) {
            errors.push(\`stray CJK in en mode for dynamic \${spec.sel} (\${el.id || el.className}): "\${txt}"\`);
          }
        }
      }
    }
    return errors;
  })()`);
  assert.deepEqual(result, [], `i18n integrity failure on ${label}: ${result.join("; ")}`);
}

export async function assertDragStripClearance(page, label = "dashboard") {
  const minTop = INCLUDE_M1 ? 42 : 24;
  const info = await page.evaluate(`(() => {
    const ws = document.querySelector(".workspace");
    if (ws) ws.scrollTop = 0;
    const padTop = ws ? parseFloat(getComputedStyle(ws).paddingTop) : 0;
    const activePanel = document.querySelector(".tab-panel.active");
    const hdr = activePanel ? activePanel.querySelector(".page-header") : null;
    const hdrTop = hdr ? hdr.getBoundingClientRect().top : null;
    return { padTop, hdrTop };
  })()`);
  assert.ok(
    info.hdrTop !== null && info.hdrTop >= minTop,
    `Expected active .page-header top >= ${minTop} on ${label}, got ${JSON.stringify(info)}`,
  );
  if (INCLUDE_M1) {
    assert.ok(
      info.padTop >= 46,
      `Expected .workspace paddingTop >= 46px under M1 on ${label}, got ${info.padTop}`,
    );
  }
}

export async function assertPopoverIntegrity(page, label = "popover") {
  const info = await page.evaluate(`(() => {
    const pick = (r) => r ? { left: r.left, top: r.top, right: r.right, bottom: r.bottom, width: r.width, height: r.height } : null;
    const iw = window.innerWidth;
    const ih = window.innerHeight;
    const brand = document.getElementById("popBrandBtn");
    const moreBtn = document.getElementById("popMoreBtn");
    const glow = document.getElementById("popLampCard");
    const guard = document.getElementById("popGuardCard");
    const upd = document.getElementById("popUpdateBar");
    const footBtn = document.getElementById("footDashBtn");
    const menu = document.getElementById("popMoreMenu");
    return {
      iw,
      ih,
      noLegacyFooter: !document.querySelector(".pop-footer"),
      noLegacyFocusCard: !document.getElementById("popFocusCard"),
      brand: brand ? pick(brand.getBoundingClientRect()) : null,
      moreBtn: moreBtn ? pick(moreBtn.getBoundingClientRect()) : null,
      glow: glow ? pick(glow.getBoundingClientRect()) : null,
      guard: guard ? pick(guard.getBoundingClientRect()) : null,
      glowBg: glow ? getComputedStyle(glow).backgroundImage : "",
      guardBg: guard ? getComputedStyle(guard).backgroundImage : "",
      upd: upd && !upd.hidden ? pick(upd.getBoundingClientRect()) : null,
      footBtn: footBtn && !footBtn.hidden ? pick(footBtn.getBoundingClientRect()) : null,
      mr: menu && !menu.hidden ? pick(menu.getBoundingClientRect()) : null,
    };
  })()`);
  assert.equal(info.noLegacyFooter, true, `Unexpected legacy .pop-footer on ${label}`);
  assert.equal(info.noLegacyFocusCard, true, `Unexpected legacy #popFocusCard on ${label}`);
  assert.ok(info.brand && info.moreBtn && info.glow && info.guard && info.footBtn, `Missing header, gradient cards, or #footDashBtn on ${label}`);
  assert.ok(info.glowBg.includes("linear-gradient"), `Expected #popLampCard linear-gradient on ${label}, got ${info.glowBg}`);
  assert.ok(info.guardBg.includes("linear-gradient"), `Expected #popGuardCard linear-gradient on ${label}, got ${info.guardBg}`);
  for (const [name, r] of [
    ["#popLampCard", info.glow],
    ["#popGuardCard", info.guard],
  ]) {
    assert.ok(
      r.width >= 240 && r.height >= 80 && r.left >= 0 && r.right <= info.iw + 1 && r.top >= 0 && r.bottom <= info.ih + 2,
      `${name} out of bounds on ${label}: ${JSON.stringify(r)} iw=${info.iw} ih=${info.ih}`,
    );
  }
  assert.ok(
    info.brand.bottom <= info.glow.top + 2 && info.glow.bottom <= info.guard.top + 2,
    `Cards overlapping vertically on ${label}: brand=${info.brand.bottom}, glow=${info.glow.top}..${info.glow.bottom}, guard=${info.guard.top}`,
  );
  if (info.upd) {
    assert.ok(
      info.upd.top >= info.guard.bottom - 1 &&
        info.upd.left >= 0 &&
        info.upd.right <= info.iw + 1 &&
        info.upd.bottom <= info.ih + 2,
      `#popUpdateBar outside viewport on ${label}: ${JSON.stringify(info.upd)} iw=${info.iw} ih=${info.ih}`,
    );
  }
  const aboveFootBottom = info.upd ? info.upd.bottom : info.guard.bottom;
  assert.ok(
    info.footBtn.width >= 240 &&
      info.footBtn.height >= 28 &&
      info.footBtn.top >= aboveFootBottom - 1 &&
      info.footBtn.left >= 0 &&
      info.footBtn.right <= info.iw + 1 &&
      info.footBtn.bottom <= info.ih + 2,
    `#footDashBtn out of bounds on ${label}: ${JSON.stringify(info.footBtn)} above=${aboveFootBottom} iw=${info.iw} ih=${info.ih}`,
  );
  if (info.mr) {
    assert.ok(
      info.mr.top >= 0 && info.mr.left >= 0 && info.mr.right <= info.iw + 1 && info.mr.bottom <= info.ih + 1,
      `#popMoreMenu clipped outside viewport on ${label}: ${JSON.stringify(info.mr)} iw=${info.iw} ih=${info.ih}`,
    );
  }
}
