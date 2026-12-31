const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const source = fs.readFileSync(require('node:path').join(__dirname, '../lightbar_proximity/ui/client.js'), 'utf8');
function client(fetch) {
  const controls = [{disabled:false}, {disabled:true}];
  const context = {window:{__LIGHTBAR_TOKEN__:'test-session'}, fetch,
    document:{body:{setAttribute(){}}, querySelectorAll:()=>controls},
    setTimeout, clearTimeout, AbortController, Map, Promise};
  vm.runInNewContext(source, context);
  return {api:context.window.LumiClient, controls};
}
function response(data, ok=true) { return {ok, status:ok?200:500, json:async()=>data}; }

test('HTTP 200 with ok:false rejects and displays the backend error', async()=>{
  const {api} = client(async()=>response({ok:false,error:'device offline'}));
  let notice;
  api.configure({onError:e=>notice=e.message});
  await assert.rejects(api.post('/api/power',{power_on:true}), /device offline/);
  assert.equal(notice, 'device offline');
  assert.equal(api.isBusy(),false);
});
test('writes serialize, restore disabled controls, and do not put tokens in URLs', async()=>{
  let release;
  const barrier = new Promise(resolve=>release=resolve);
  const calls=[];
  const {api,controls} = client(async(path,opts)=>{
    calls.push({path,opts});
    if(calls.length===1) await barrier;
    return response({ok:true});
  });
  const first=api.post('/api/config',{auto_enabled:false});
  const second=api.post('/api/config',{auto_enabled:true});
  await Promise.resolve();
  assert.equal(calls.length,1);
  assert.ok(controls.every(c=>c.disabled));
  release();
  await Promise.all([first,second]);
  assert.equal(calls.length,2);
  assert.equal(calls[0].path,'/api/config');
  assert.equal(calls[0].opts.headers['X-LightBar-Token'],'test-session');
  assert.deepEqual(controls.map(c=>c.disabled),[false,true]);
});
test('one failed write does not prevent the next command', async()=>{
  let n=0;
  const {api}=client(async()=>response(++n===1?{ok:false,error:'failed'}:{ok:true}));
  await assert.rejects(api.post('/api/config',{}));
  assert.equal((await api.post('/api/config',{})).ok,true);
});
test('primary success with a partial group failure shows a warning', async()=>{
  let warning;
  const {api}=client(async()=>response({ok:true,warning:'1/2 lights responded'}));
  api.configure({onNotice:m=>warning=m});
  assert.equal((await api.post('/api/power',{})).ok,true);
  assert.equal(warning,'1/2 lights responded');
});
test('both pickers receive real primary property IDs and separate backlights',()=>{
  const {api}=client();
  const devices=[{did:'1',name:'Desk',siid:5,piid:7,
    secondary_services:[{on_siid:6,on_piid:2,name:'Backlight'}]}];
  const result=api.deviceServices(devices);
  assert.equal(result.length,2);
  assert.equal(result[0].siid,5);
  assert.equal(result[0].piid,7);
  assert.equal(result[1].siid,6);
  assert.equal(result[1].piid,2);
  assert.equal(result[1].is_secondary_light,true);
  assert.equal(devices.length,1);
});

test('unknown or invalid readings never display invented hardware values',()=>{
  const {api}=client();
  assert.equal(api.reading(null,'%'),'—');
  assert.equal(api.reading(undefined,' K'),'—');
  assert.equal(api.reading(NaN,'%'),'—');
  assert.equal(api.reading(25,'%'),'25%');
});

test('quiet background actions do not freeze UI controls or mark client busy', async()=>{
  let release;
  const barrier = new Promise(resolve=>release=resolve);
  let lastSelector = '';
  const controls = [{disabled:false}];
  const context = {
    window:{__LIGHTBAR_TOKEN__:'test-session'},
    fetch:async()=>{ await barrier; return response({ok:true}); },
    document:{body:{setAttribute(){}}, querySelectorAll:sel=>{ lastSelector = sel; return controls; }},
    setTimeout, clearTimeout, AbortController, Map, Promise,
  };
  vm.runInNewContext(source, context);
  const api = context.window.LumiClient;
  const req = api.post('/api/action', {action:'ble_scan_start'});
  await Promise.resolve();
  assert.equal(api.isBusy(), false);
  assert.equal(controls[0].disabled, false);
  release();
  assert.equal((await req).ok, true);

  await api.post('/api/config', {auto_enabled:true});
  assert.match(lastSelector, /button:not\(\[data-no-busy\]\)/);
});

test('i18n zh/en dictionaries are symmetric and cover all HTML data-i18n keys', () => {
  const path = require('node:path');
  const uiDir = path.join(__dirname, '../lightbar_proximity/ui');
  const i18nSrc = fs.readFileSync(path.join(uiDir, 'i18n.js'), 'utf8');
  const ctx = { window: {}, navigator: { language: 'zh-CN' } };
  ctx.window = ctx;
  vm.runInNewContext(i18nSrc, ctx);
  const dict = ctx.LumiI18n && ctx.LumiI18n.STRINGS;
  assert.ok(dict && dict.zh && dict.en);

  const zhKeys = Object.keys(dict.zh).sort();
  const enKeys = Object.keys(dict.en).sort();
  const missingInEn = zhKeys.filter(k => !(k in dict.en));
  const missingInZh = enKeys.filter(k => !(k in dict.zh));
  assert.deepEqual(missingInEn, [], `Keys missing in en: ${missingInEn.join(', ')}`);
  assert.deepEqual(missingInZh, [], `Keys missing in zh: ${missingInZh.join(', ')}`);

  for (const htmlFile of ['index.html', 'popover.html']) {
    const html = fs.readFileSync(path.join(uiDir, htmlFile), 'utf8');
    const matches = [...html.matchAll(/data-i18n(?:-title|-placeholder)?="([^"]+)"/g)];
    for (const m of matches) {
      const key = m[1];
      assert.ok(key in dict.zh, `${htmlFile} references missing zh i18n key: ${key}`);
      assert.ok(key in dict.en, `${htmlFile} references missing en i18n key: ${key}`);
    }
  }
});

test('app.js and popover.js compile cleanly and v1.4.0 UI hooks + copy invariants hold', () => {
  const path = require('node:path');
  const uiDir = path.join(__dirname, '../lightbar_proximity/ui');

  for (const jsFile of ['app.js', 'popover.js', 'i18n.js', 'client.js']) {
    const code = fs.readFileSync(path.join(uiDir, jsFile), 'utf8');
    assert.doesNotThrow(() => new vm.Script(code, { filename: jsFile }));
  }

  const indexHtml = fs.readFileSync(path.join(uiDir, 'index.html'), 'utf8');
  const popoverHtml = fs.readFileSync(path.join(uiDir, 'popover.html'), 'utf8');

  for (const id of [
    'tab-lighting',
    'tab-rhythm',
    'tab-proximity',
    'tab-devices',
    'tab-settings',
    'moduleSplash',
    'moduleSeg',
    'footVerBtn',
    'footUpdateBadge',
    'autoEnabledSwitch',
    'autoDimSwitch',
    'homeRhythmSwitch',
    'openAutoDrawerBtn',
    'autoRulesSection',
    'advRulesMenu',
    'advRulesSummary',
    'curveSection',
    'curveMenuSummary',
    'bleStateSeg',
    'sceneDailyBtn',
    'sceneWorkBtn',
    'sceneRestBtn',
    'lampManualChip',
    'homeDisplayCard',
    'homeDisplayAutoSwitch',
    'homeDisplayRestoreBtn',
    'bleDeviceDropdown',
    'bleDeviceDropdownBtn',
    'bleDeviceDropdownMenu',
    'bleDeviceSelect',
    'bleBackupMenu',
    'bleBackupSummary',
    'bleBackupDeviceDropdown',
    'bleBackupDeviceDropdownBtn',
    'bleBackupDeviceDropdownMenu',
    'bleBackupDeviceSelect',
    'bleMoreActionsMenu',
    'bleMoreActionsSummary',
    'bleAuthCard',
    'bleAuthReadyBadge',
    'bleDiagDetails',
    'bleDiagSummary',
    'bleAdvTimingMenu',
    'bleAdvTimingSummary',
    'bleActiveRolePill',
    'bleSwitchSessionRoleBtn',
    'bleApproachDelayChips',
    'bleLockNowBtn',
    'bleAdvancedDetails',
    'rhythmCurveSvg',
    'focusSecMenu',
    'breakSecMenu',
    'focusStartBtn',
    'focusAutoCycleSwitch',
    'breakEnabledSwitch',
    'lampRhythmBadge',
    'mijiaSection',
    'mijiaDiagMenu',
    'mijiaDiagSummary',
    'mijiaLogoutBtn',
    'displaySection',
    'aboutCard',
    'aboutVersionTag',
    'updateStatusTitle',
    'updateStatusSub',
    'updateProgressWrap',
    'updateProgressFill',
    'updateNotesBox',
    'updateActionBtn',
    'autoUpdateSwitch',
  ]) {
    assert.match(indexHtml, new RegExp(`id="${id}"`), `index.html missing #${id}`);
  }

  for (const id of [
    'popRoot',
    'popBrandBtn',
    'popMoreWrap',
    'popMoreBtn',
    'popMoreMenu',
    'moreDashBtn',
    'moreRulesBtn',
    'moreBleRoleSwitchBtn',
    'moreThemeBtn',
    'moreLangBtn',
    'moreLogBtn',
    'moreQuitBtn',
    'popLampCard',
    'popGlowOpenBtn',
    'popPowerBtn',
    'popPowerLabel',
    'popBanner',
    'popBannerText',
    'popBannerBtn',
    'popSlidersWrap',
    'popBrightBlock',
    'popBrightVal',
    'popBrightSlider',
    'popCtBlock',
    'popCtVal',
    'popCtSlider',
    'popAutoPowerBtn',
    'popAutoAmbientBtn',
    'popAutoRhythmBtn',
    'popFocusPillBtn',
    'popFocusLabel',
    'popFocusClock',
    'popFocusStopBtn',
    'popRestoreBtn',
    'popBreakStrip',
    'popBreakText',
    'popBreakSnoozeBtn',
    'popBreakSkipBtn',
    'popGuardCard',
    'popGuardOpenBtn',
    'popGuardStatusWrap',
    'popGuardStatusDot',
    'popGuardStatusPill',
    'popGuardSub',
    'popBleUnlockBtn',
    'popBleLockBtn',
    'popBlePauseBtn',
    'popBleLockNowBtn',
    'popUpdateBar',
    'popUpdateText',
    'popUpdateBtn',
    'footDashBtn',
    'popToast',
  ]) {
    assert.match(popoverHtml, new RegExp(`id="${id}"`), `popover.html missing #${id}`);
  }

  // v2.0 wireless battery UI completely removed across HTML, JS, CSS & i18n
  for (const removedId of [
    'wirelessSection',
    'wirelessActiveList',
    'wirelessPairedList',
    'wirelessRefreshBtn',
    'menubarMinBattSwitch',
    'wirelessHudSwitch',
    'wirelessHudPreviewBtn',
    'wirelessLowBattSwitch',
    'wirelessThreshChips',
  ]) {
    assert.doesNotMatch(indexHtml, new RegExp(`id="${removedId}"`), `index.html must not contain #${removedId}`);
  }
  assert.doesNotMatch(indexHtml, /data-scroll-target="wirelessSection"/, 'index.html must not contain wireless scroll chip');
  for (const removedPopId of [
    'popWirelessCard',
    'popWirelessList',
    'popWirelessRefreshBtn',
    'popWirelessMoreBtn',
    'moreBlePauseBtn',
    'popGlowBlock',
    'popLuxPill',
    'popSceneRow',
    'popSceneDaily',
    'popGroupBar',
    'popFocusCard',
    'popFocusDurChips',
    'popBleStateSeg',
  ]) {
    assert.doesNotMatch(popoverHtml, new RegExp(`id="${removedPopId}"`), `popover.html must not contain #${removedPopId}`);
  }
  for (const rel of ['index.html', 'popover.html', 'app.js', 'popover.js', 'client.js', 'i18n.js', 'styles.css', 'popover.css']) {
    const src = fs.readFileSync(path.join(uiDir, rel), 'utf8');
    assert.doesNotMatch(src, /wireless_|pop_wireless_|menubar_show_min_battery|pop-w-row/, `${rel} must not contain leftover wireless identifiers`);
  }

  // Popover brand, module open & bottom dashboard buttons must carry data-no-busy="true"
  for (const id of ['popBrandBtn', 'popGlowOpenBtn', 'popGuardOpenBtn', 'footDashBtn']) {
    assert.match(
      popoverHtml,
      new RegExp(`id="${id}"[^>]*data-no-busy="true"`),
      `popover.html #${id} must carry data-no-busy="true"`,
    );
  }

  // Forbidden legacy copy must never appear in UI sources
  const forbiddenPhrases = [
    '仅在家中',
    '家庭 Wi-Fi',
    '离家',
    '10 分钟后恢复',
    '靠近时开灯需要辅助功能权限',
    'device_online !== false',
  ];
  for (const rel of ['index.html', 'popover.html', 'app.js', 'popover.js', 'i18n.js']) {
    const content = fs.readFileSync(path.join(uiDir, rel), 'utf8');
    for (const phrase of forbiddenPhrases) {
      assert.ok(!content.includes(phrase), `${rel} contains forbidden phrase: ${phrase}`);
    }
    assert.doesNotMatch(content, /airbuddy/i, `${rel} must not contain external AirBuddy references`);
  }

  // v2.0 scrollable two-gradient-card Popover (no legacy sticky footer) + Dashboard multi-group composer hooks
  const popCss = fs.readFileSync(path.join(uiDir, 'popover.css'), 'utf8');
  assert.match(popCss, /overflow-y:\s*auto/);
  assert.match(popCss, /linear-gradient\(135deg,\s*#F7B547\s+0%,\s*#D9781A\s+100%\)/i);
  assert.match(popCss, /linear-gradient\(135deg,\s*#5B8CFF\s+0%,\s*#3A55D4\s+100%\)/i);
  assert.doesNotMatch(popCss, /\.pop-footer\b/, 'popover.css must not include legacy sticky footer');
  assert.match(popCss, /\.pop-open-btn\b/, 'popover.css must style bottom #footDashBtn (.pop-open-btn)');
  assert.match(popoverHtml, /id="moreDashBtn"/, 'popover.html missing #moreDashBtn');
  assert.match(popoverHtml, /id="footDashBtn"/, 'popover.html missing #footDashBtn');
  for (const id of ['lampSyncStateBtn', 'lightGroupsSection', 'newLightGroupBtn', 'groupComposerBox', 'groupComposerDevices', 'lightGroupsList']) {
    assert.match(indexHtml, new RegExp(`id="${id}"`), `index.html missing #${id}`);
  }

  // v1.4.5 live-slider smoothness, __lbRefresh busy deferral, multiline toast & probe feedback
  for (const id of ['popBrightSlider', 'popCtSlider']) {
    assert.match(
      popoverHtml,
      new RegExp(`id="${id}"[^>]*data-no-busy="true"`),
      `popover.html slider #${id} must carry data-no-busy="true"`,
    );
  }
  for (const id of ['lampBrightSlider', 'lampCtSlider', 'homeDisplayBrightSlider']) {
    assert.match(
      indexHtml,
      new RegExp(`id="${id}"[^>]*data-no-busy="true"`),
      `index.html slider #${id} must carry data-no-busy="true"`,
    );
  }
  for (const rel of ['popover.js', 'app.js']) {
    const js = fs.readFileSync(path.join(uiDir, rel), 'utf8');
    assert.match(js, /window\.__lbRefresh\s*=\s*requestRefresh/, `${rel} must defer __lbRefresh via requestRefresh`);
    assert.match(js, /dragSeq/, `${rel} must guard live slider drags with dragSeq`);
    assert.match(js, /addEventListener\(\s*["']change["']/, `${rel} must flush live slider on change`);
    assert.match(js, /onBusy\s*:/, `${rel} must wire Client.configure({ onBusy })`);
    assert.match(js, /formatLanProbeFeedback/, `${rel} must format LAN probe feedback`);
  }
  assert.match(popCss, /\.pop-toast[\s\S]*?white-space:\s*normal/);
  const appCss = fs.readFileSync(path.join(uiDir, 'styles.css'), 'utf8');
  assert.match(appCss, /\.toast[\s\S]*?white-space:\s*normal/);

  // v1.4.6 reconstructed squircle logo, WCAG contrast & typography floor, and UI visual bug fixes
  for (const [name, html] of [['index.html', indexHtml], ['popover.html', popoverHtml]]) {
    const svgMatch = html.match(/<svg class="lumi-halo-mark"[\s\S]*?<\/svg>/);
    assert.ok(svgMatch, `${name} missing .lumi-halo-mark SVG`);
    assert.match(svgMatch[0], /<clipPath/, `${name} brand mark must use squircle clipPath`);
    assert.match(svgMatch[0], /rx="7\.6"/, `${name} brand mark must render rounded squircle housing`);
    assert.match(svgMatch[0], /width="8\.7"/, `${name} brand mark must use restored plump capsule pillar`);
    assert.doesNotMatch(svgMatch[0], /--mark-halo-stroke/, `${name} brand mark must not use legacy wireframe ring`);
  }

  const qrTag = indexHtml.match(/<img[^>]*id="qrImage"[^>]*>/);
  assert.ok(qrTag && /src="data:image\/svg\+xml/.test(qrTag[0]), 'index.html #qrImage must have placeholder SVG src');
  const settingsBtn = indexHtml.match(/id="navBtnSettings"[\s\S]*?<\/button>/);
  assert.ok(settingsBtn && /<circle cx="7\.5" cy="5\.5"/.test(settingsBtn[0]), 'index.html #navBtnSettings must use sliders icon');

  for (const [cssName, css] of [['styles.css', appCss], ['popover.css', popCss]]) {
    assert.doesNotMatch(css, /font-size:\s*([0-9]|1[01])(?:\.[0-9]+)?px/, `${cssName} contains sub-12px font regression`);
  }

  for (const jsName of ['app.js', 'popover.js']) {
    const jsSrc = fs.readFileSync(path.join(uiDir, jsName), 'utf8');
    assert.doesNotMatch(jsSrc, /document\.querySelector\s*\(/, `${jsName} must never call document.querySelector(...)`);
  }

  const i18nSrc = fs.readFileSync(path.join(uiDir, 'i18n.js'), 'utf8');
  const i18nCtx = { window: {}, navigator: { language: 'zh-CN' } };
  i18nCtx.window = i18nCtx;
  vm.runInNewContext(i18nSrc, i18nCtx);
  assert.equal(i18nCtx.LumiI18n.modeLabel('zh', 2, 'Warmth'), '温馨');
  assert.equal(i18nCtx.LumiI18n.modeLabel('en', 2, 'Warmth'), 'Warm');

  const popJs = fs.readFileSync(path.join(uiDir, 'popover.js'), 'utf8');
  assert.match(popJs, /updateSliderFill/, 'popover.js must drive slider --pct track fill');
  assert.match(popJs, /popFocusPillBtn/, 'popover.js must wire #popFocusPillBtn');
  assert.match(popJs, /popBlePauseBtn/, 'popover.js must wire 3-state #popBlePauseBtn');
  assert.match(appCss, /\.seg-btn[\s\S]*?white-space:\s*nowrap/, 'styles.css .seg-btn must prevent vertical character wrapping');
  assert.match(popCss, /\.pop-pill[\s\S]*?white-space:\s*nowrap/, 'popover.css .pop-pill must prevent wrapping');

  const appJs = fs.readFileSync(path.join(uiDir, 'app.js'), 'utf8');
  assert.match(appJs, /isPrimary && s\.device_online != null \? s\.device_online === true : dev\.online/, 'app.js must derive primary device online state from live s.device_online');
  assert.match(appJs, /focusAutoCycleSwitch[\s\S]*?focus_auto_cycle/, 'app.js must wire #focusAutoCycleSwitch to focus_auto_cycle');

  assert.doesNotMatch(popCss, /\.pop-root[\s\S]*?min-height:\s*100vh/, 'popover.css must not apply min-height: 100vh to .pop-root');
  assert.doesNotMatch(popJs, /extra\s*=\s*menuOpen\s*\?\s*132/, 'popover.js reportHeight must use minimum height guard instead of additive menu slack');

  // F1/F2/F5/F8 HTML hooks, 10 pruned controls removed, & secondary menus collapsed by default
  for (const id of [
    'rhythmStagesDetails',
    'rhythmStagesSummary',
    'focusSecMenu',
    'focusAdvancedDetails',
    'focusDetailsSummary',
    'breakSecMenu',
    'breakAdvancedDetails',
    'breakDetailsSummary',
    'openAtLoginRow',
    'openAtLoginSwitch',
    'openLogBtn',
    'quitAppBtn',
  ]) {
    assert.match(indexHtml, new RegExp(`id="${id}"`), `index.html missing hook #${id}`);
  }
  for (const prunedId of [
    'navBtnProximityAdv',
    'tab-proximityAdv',
    'bleUnlockModeRow',
    'bleUnlockModeSeg',
    'bleLockMethodRow',
    'bleLockMethodSeg',
    'bleScanMinChips',
    'bleNotifyLockSwitch',
    'bleAwayLockGuardSwitch',
    'bleAwayLockGuardIntervalRow',
    'bleAwayLockGuardIntervalChips',
    'bleEventScriptSwitch',
    'bleScriptRow',
    'lampModeDetails',
    'lampModeGrid',
    'lampModeCurrentBadge',
    'displayGammaSwitch',
    'displayBrightSlider',
    'displayManualChip',
    'displayRestoreBtn',
    'displayAutoSwitch',
    'breakNaturalResetChips',
    'cueGlowCard',
    'systemStatusPills',
  ]) {
    assert.doesNotMatch(indexHtml, new RegExp(`id="${prunedId}"`), `index.html must not contain pruned #${prunedId}`);
  }
  for (const secMenuId of [
    'focusSecMenu',
    'breakSecMenu',
    'rhythmStagesDetails',
    'mijiaDiagMenu',
    'advRulesMenu',
    'curveSection',
    'bleBackupMenu',
    'bleMoreActionsMenu',
    'bleAuthCard',
    'bleDiagDetails',
    'bleAdvTimingMenu',
  ]) {
    const tagM = indexHtml.match(new RegExp(`<details\\b[^>]*id="${secMenuId}"[^>]*>`));
    assert.ok(tagM, `index.html #${secMenuId} must be a <details> secondary menu`);
    assert.doesNotMatch(tagM[0], /\bopen\b/, `index.html #${secMenuId} must be collapsed by default (no open attribute)`);
  }
  // Tab 2: Focus / Break are clean single-column cards with collapsed <details class="sec-menu">
  for (const cardId of ['focusMainCard', 'breakMainCard']) {
    const startIdx = indexHtml.indexOf(`id="${cardId}"`);
    const endIdx = indexHtml.indexOf('</article>', startIdx);
    const cardHtml = indexHtml.slice(startIdx, endIdx);
    assert.doesNotMatch(cardHtml, /class="wellness-split"/, `#${cardId} must not use 2-column .wellness-split`);
    assert.match(cardHtml, /<details\s+class="sec-menu"/, `#${cardId} must tuck secondary rules into <details class="sec-menu">`);
  }
  assert.doesNotMatch(indexHtml, /class="two-col-grid wellness-grid"/, 'Focus/Break must not sit in a half-width two-column grid');
  const dashCss = fs.readFileSync(path.join(uiDir, 'styles.css'), 'utf8');
  assert.match(dashCss, /\.inline-num-input::-webkit-inner-spin-button/, 'styles.css must hide native spin arrows on #focusCustomMinInput');
  assert.match(dashCss, /#focusPresetRow[\s\S]*?flex-wrap:\s*wrap/, 'styles.css #focusPresetRow must wrap cleanly inside .focus-hero-box');
  assert.doesNotMatch(dashCss, /#focusPresetRow\s*\{[^}]*flex-wrap:\s*nowrap/, 'styles.css #focusPresetRow must not force nowrap overflow');
  assert.match(dashCss, /\.focus-hero-box[\s\S]*?overflow:\s*hidden/, 'styles.css .focus-hero-box must guard against horizontal overflow');
  assert.match(dashCss, /\.desk-grid\.has-display[\s\S]*?align-items:\s*start/, 'styles.css .desk-grid.has-display must use align-items: start without empty vertical voids');
  assert.doesNotMatch(dashCss, /#homeDisplayCard\s+\.slider-group\.compact-slider\s*\{[^}]*margin:\s*auto\s+0/, 'styles.css #homeDisplayCard slider must not stretch with margin: auto 0');
  for (const [htmlName, htmlContent] of [['index.html', indexHtml], ['popover.html', popoverHtml]]) {
    const rangeInputs = [...htmlContent.matchAll(/<input\b[^>]*type="range"[^>]*>/g)];
    assert.ok(rangeInputs.length > 0, `${htmlName} should contain range sliders`);
    for (const m of rangeInputs) {
      assert.match(m[0], /\bdata-no-busy="true"/, `${htmlName} range slider missing data-no-busy="true": ${m[0]}`);
    }
  }
});

test('i18n.js has zero dead keys, full JS t() coverage, data-i18n-aria parity, and placeholder symmetry', () => {
  const path = require('node:path');
  const uiDir = path.join(__dirname, '../lightbar_proximity/ui');
  const i18nSrc = fs.readFileSync(path.join(uiDir, 'i18n.js'), 'utf8');
  const ctx = { window: {}, navigator: { language: 'zh-CN' } };
  ctx.window = ctx;
  vm.runInNewContext(i18nSrc, ctx);
  const dict = ctx.LumiI18n.STRINGS;

  const extractVars = (str) => [...String(str).matchAll(/\{([a-zA-Z0-9_]+)\}/g)].map(m => m[1]).sort();
  for (const key of Object.keys(dict.zh)) {
    assert.deepEqual(
      extractVars(dict.zh[key]),
      extractVars(dict.en[key]),
      `Placeholder {var} mismatch between zh and en for key: ${key}`,
    );
  }

  const indexHtml = fs.readFileSync(path.join(uiDir, 'index.html'), 'utf8');
  const popoverHtml = fs.readFileSync(path.join(uiDir, 'popover.html'), 'utf8');
  const appJs = fs.readFileSync(path.join(uiDir, 'app.js'), 'utf8');
  const popJs = fs.readFileSync(path.join(uiDir, 'popover.js'), 'utf8');

  const referenced = new Set();
  for (const html of [indexHtml, popoverHtml]) {
    for (const m of html.matchAll(/data-i18n(?:-title|-placeholder|-aria)?="([^"]+)"/g)) {
      const key = m[1];
      assert.ok(key in dict.zh, `HTML references missing zh i18n key: ${key}`);
      assert.ok(key in dict.en, `HTML references missing en i18n key: ${key}`);
      referenced.add(key);
    }
  }
  for (const [jsName, js] of [['app.js', appJs], ['popover.js', popJs]]) {
    for (const m of js.matchAll(/\bt\(\s*["']([a-zA-Z0-9_]+)["'](?:\s*,\s*\{([^}]*)\})?/g)) {
      const key = m[1];
      assert.ok(key in dict.zh, `${jsName} t() references missing zh key: ${key}`);
      assert.ok(key in dict.en, `${jsName} t() references missing en key: ${key}`);
      referenced.add(key);
      if (m[2]) {
        const expected = new Set(extractVars(dict.zh[key]));
        const passed = new Set([...m[2].matchAll(/([a-zA-Z0-9_]+)\s*:/g)].map(x => x[1]));
        for (const reqVar of expected) {
          assert.ok(passed.has(reqVar), `${jsName} t("${key}", {...}) missing placeholder {${reqVar}}`);
        }
      }
    }
    for (const m of js.matchAll(/\brunAction\([^,]+,\s*["']([a-zA-Z0-9_]+)["']/g)) {
      const key = m[1];
      assert.ok(key in dict.zh, `${jsName} runAction() references missing zh key: ${key}`);
      assert.ok(key in dict.en, `${jsName} runAction() references missing en key: ${key}`);
      referenced.add(key);
    }
    for (const m of js.matchAll(/["']([a-zA-Z0-9_]+)["']/g)) {
      const tok = m[1];
      if ((tok in dict.zh) && tok !== 'power_on' && tok !== 'group_count' && tok !== 'back') {
        referenced.add(tok);
      }
    }
  }

  const dynamicPrefixes = ['mode_', 'cat_', 'rhythm_phase_'];
  const dynamicExact = new Set(['tag_mesh', 'scene_daily', 'scene_work', 'scene_rest']);
  const deadKeys = Object.keys(dict.zh).filter(
    k => !referenced.has(k) && !dynamicExact.has(k) && !dynamicPrefixes.some(p => k.startsWith(p)),
  );
  assert.deepEqual(deadKeys, [], `Dead unreferenced i18n keys found: ${deadKeys.join(', ')}`);
});

function createDomTestHarness(htmlRel, jsRel, fetchHandler) {
  const path = require('node:path');
  const uiDir = path.join(__dirname, '../lightbar_proximity/ui');
  const html = fs.readFileSync(path.join(uiDir, htmlRel), 'utf8');

  class MockClassList {
    constructor(el) { this.el = el; this.set = new Set(); }
    _syncFromAttr(str) {
      this.set = new Set(String(str || '').trim().split(/\s+/).filter(Boolean));
    }
    add(...cls) { cls.forEach(c => this.set.add(c)); }
    remove(...cls) { cls.forEach(c => this.set.delete(c)); }
    toggle(c, force) {
      if (force === undefined) {
        if (this.set.has(c)) { this.set.delete(c); return false; }
        this.set.add(c); return true;
      }
      if (force) this.set.add(c); else this.set.delete(c);
      return !!force;
    }
    contains(c) { return this.set.has(c); }
  }

  let docRef;
  class MockElement {
    constructor(tagName) {
      this.tagName = String(tagName || 'div').toUpperCase();
      this.id = '';
      this.attributes = {};
      this.children = [];
      this.parentNode = null;
      this.listeners = {};
      this.classList = new MockClassList(this);
      this.style = { setProperty(k, v) { this[k] = String(v); } };
      this.hidden = false;
      this.open = false;
      this.disabled = false;
      this.checked = false;
      this.selected = false;
      this.value = '';
      this.textContent = '';
      this._innerHTML = '';
      this.scrollHeight = 420;
    }
    get innerHTML() { return this._innerHTML; }
    set innerHTML(v) {
      this._innerHTML = String(v || '');
      if (this._innerHTML === '') this.children = [];
    }
    get className() { return [...this.classList.set].join(' '); }
    set className(v) { this.classList._syncFromAttr(v); }
    setAttribute(k, v) {
      const sv = String(v);
      this.attributes[k] = sv;
      if (k === 'id') { this.id = sv; docRef._byId.set(sv, this); }
      else if (k === 'class') this.classList._syncFromAttr(sv);
      else if (k === 'value') this.value = sv;
      else if (k === 'hidden') this.hidden = true;
      else if (k === 'open') this.open = true;
      else if (k === 'disabled') this.disabled = true;
    }
    getAttribute(k) {
      if (k === 'id') return this.id || null;
      if (k === 'class') return this.className || null;
      return Object.prototype.hasOwnProperty.call(this.attributes, k) ? this.attributes[k] : null;
    }
    hasAttribute(k) {
      if (k === 'hidden') return !!this.hidden;
      if (k === 'open') return !!this.open;
      if (k === 'disabled') return !!this.disabled;
      return Object.prototype.hasOwnProperty.call(this.attributes, k);
    }
    appendChild(child) {
      child.parentNode = this;
      this.children.push(child);
      return child;
    }
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    }
    dispatchEvent(ev) {
      ev.target = ev.target || this;
      ev.currentTarget = this;
      ev.preventDefault = ev.preventDefault || (() => { ev.defaultPrevented = true; });
      ev.stopPropagation = ev.stopPropagation || (() => { ev._stopped = true; });
      let cur = this;
      while (cur) {
        const list = (cur.listeners && cur.listeners[ev.type]) || [];
        for (const fn of list) fn.call(cur, ev);
        if (typeof cur['on' + ev.type] === 'function') cur['on' + ev.type].call(cur, ev);
        if (ev._stopped) break;
        cur = cur.parentNode;
      }
      if (!ev._stopped && docRef.listeners[ev.type]) {
        for (const fn of docRef.listeners[ev.type]) fn.call(docRef, ev);
      }
    }
    focus() { docRef.activeElement = this; }
    blur() { if (docRef.activeElement === this) docRef.activeElement = null; }
    scrollIntoView() {}
    getBoundingClientRect() {
      if (this.id === 'popMoreMenu' && !this.hidden) return { top: 44, bottom: 342, height: 298, width: 192 };
      return { top: 0, bottom: 420, height: 420, width: 320 };
    }
    contains(other) {
      let cur = other;
      while (cur) {
        if (cur === this) return true;
        cur = cur.parentNode;
      }
      return false;
    }
    querySelectorAll(sel) { return docRef._matchAll(this, sel); }
  }

  function matchesSimple(el, part) {
    let rest = part.trim();
    if (!rest) return false;
    const tagM = rest.match(/^([a-zA-Z0-9_-]+)/);
    if (tagM) {
      if (el.tagName.toLowerCase() !== tagM[1].toLowerCase()) return false;
      rest = rest.slice(tagM[0].length);
    }
    while (rest.length > 0) {
      if (rest[0] === '#') {
        const m = rest.match(/^#([a-zA-Z0-9_-]+)/);
        if (!m || el.id !== m[1]) return false;
        rest = rest.slice(m[0].length);
      } else if (rest[0] === '.') {
        const m = rest.match(/^\.([a-zA-Z0-9_-]+)/);
        if (!m || !el.classList.contains(m[1])) return false;
        rest = rest.slice(m[0].length);
      } else if (rest[0] === '[') {
        const m = rest.match(/^\[([a-zA-Z0-9_-]+)(?:="([^"]*)")?\]/);
        if (!m) return false;
        const val = el.getAttribute(m[1]);
        if (m[2] !== undefined ? val !== m[2] : !el.hasAttribute(m[1]) && val === null) return false;
        rest = rest.slice(m[0].length);
      } else if (rest.startsWith(':not(')) {
        const end = rest.indexOf(')');
        const inner = rest.slice(5, end);
        if (matchesSimple(el, inner)) return false;
        rest = rest.slice(end + 1);
      } else {
        return false;
      }
    }
    return true;
  }

  function walkDescendants(root, out = []) {
    for (const ch of root.children) {
      out.push(ch);
      walkDescendants(ch, out);
    }
    return out;
  }

  const doc = {
    _byId: new Map(),
    listeners: {},
    activeElement: null,
    hidden: false,
    documentElement: new MockElement('html'),
    body: new MockElement('body'),
    getElementById(id) { return this._byId.get(id) || null; },
    createElement(tag) { return new MockElement(tag); },
    addEventListener(type, fn) {
      if (!this.listeners[type]) this.listeners[type] = [];
      this.listeners[type].push(fn);
    },
    dispatchEvent(ev) {
      ev.preventDefault = ev.preventDefault || (() => {});
      for (const fn of (this.listeners[ev.type] || [])) fn.call(this, ev);
    },
    _matchAll(root, selector) {
      const groups = selector.split(',').map(s => s.trim()).filter(Boolean);
      const all = walkDescendants(root);
      const matched = [];
      for (const el of all) {
        const ok = groups.some(grp => {
          const parts = grp.split(/\s+/);
          if (!matchesSimple(el, parts[parts.length - 1])) return false;
          if (parts.length === 1) return true;
          let anc = el.parentNode;
          for (let i = parts.length - 2; i >= 0; i--) {
            while (anc && !matchesSimple(anc, parts[i])) anc = anc.parentNode;
            if (!anc) return false;
            anc = anc.parentNode;
          }
          return true;
        });
        if (ok) matched.push(el);
      }
      return matched;
    },
    querySelectorAll(sel) { return this._matchAll(this.body, sel); },
  };
  docRef = doc;

  // Lightweight HTML tag tree builder for real index.html / popover.html
  const stack = [doc.body];
  const voidTags = new Set(['input', 'img', 'meta', 'link', 'br', 'hr']);
  const tagRe = /<!--[\s\S]*?-->|<(\/?)([a-zA-Z0-9_-]+)([^>]*)>/g;
  for (const m of html.matchAll(tagRe)) {
    if (!m[2]) continue;
    const isClose = m[1] === '/';
    const tag = m[2].toLowerCase();
    const rawAttrs = m[3] || '';
    if (tag === 'html' || tag === 'head' || tag === 'body' || tag === 'script' || tag === '!doctype') continue;
    if (isClose) {
      for (let i = stack.length - 1; i >= 1; i--) {
        if (stack[i].tagName.toLowerCase() === tag) { stack.length = i; break; }
      }
      continue;
    }
    const el = new MockElement(tag);
    for (const am of rawAttrs.matchAll(/([a-zA-Z0-9_:-]+)(?:="([^"]*)")?/g)) {
      const ak = am[1];
      const av = am[2];
      if (ak === '/') continue;
      if (av === undefined) {
        if (ak === 'hidden') el.hidden = true;
        if (ak === 'disabled') el.disabled = true;
        el.attributes[ak] = '';
      } else {
        el.setAttribute(ak, av);
      }
    }
    stack[stack.length - 1].appendChild(el);
    if (!voidTags.has(tag) && !rawAttrs.trim().endsWith('/')) {
      stack.push(el);
    }
  }

  let nextTimerId = 1;
  const timers = new Map();
  const intervals = [];
  const win = {
    __LIGHTBAR_TOKEN__: 'test-token',
    location: { search: '' },
    navigator: { language: 'zh-CN' },
    document: doc,
    URLSearchParams,
    matchMedia: () => ({ matches: false, addEventListener() {} }),
    setTimeout(fn, ms) {
      const id = nextTimerId++;
      timers.set(id, { fn, ms: Number(ms) || 0 });
      return id;
    },
    clearTimeout(id) { timers.delete(id); },
    setInterval(fn, ms) { intervals.push({ fn, ms }); return intervals.length; },
    clearInterval() {},
    fetch: fetchHandler,
    AbortController,
    Map,
    Set,
    Promise,
    Object,
    Array,
    Number,
    String,
    Math,
    Date,
    RegExp,
    JSON,
    Error,
    ResizeObserver: function () { return { observe() {} }; },
  };
  win.window = win;

  for (const scriptName of ['i18n.js', 'client.js', jsRel]) {
    const src = fs.readFileSync(path.join(uiDir, scriptName), 'utf8');
    vm.runInNewContext(src, win, { filename: scriptName });
  }

  async function flushMicrotasks() {
    for (let i = 0; i < 30; i++) await Promise.resolve();
  }
  async function flushAllTimers() {
    while (timers.size > 0) {
      const entries = [...timers.entries()];
      timers.clear();
      for (const [, entry] of entries) entry.fn();
      await flushMicrotasks();
    }
  }

  return { win, doc, timers, intervals, flushMicrotasks, flushAllTimers };
}

function makeBaseState(overrides = {}) {
  return Object.assign({
    ok: true,
    version: '2.1.1',
    language: 'zh',
    resolved_language: 'zh',
    ui_theme: 'light',
    did: '1',
    device_name: 'Lumi Lamp',
    model: 'xiaomi.light.bar2',
    device_online: true,
    last_known_power: true,
    last_known_brightness: 70,
    last_known_color_temp: 4500,
    color_temp_min: 2700,
    color_temp_max: 6500,
    supports_brightness: true,
    supports_color_temp: true,
    supports_mode: false,
    supported_modes: [],
    auto_enabled: true,
    auto_brightness_enabled: true,
    als_gate_enabled: true,
    als_gate_lux: 100,
    bright_lux_threshold: 100,
    min_brightness: 20,
    max_brightness: 95,
    ambient_lux: 50,
    external_display_connected: true,
    external_displays: [{ name: 'Studio Display', supports_ddc: true }],
    last_display_brightness: 60,
    display_min_brightness: 15,
    display_max_brightness: 95,
    display_max_lux: 350,
    display_auto_brightness_enabled: true,
    open_at_login: false,
    open_at_login_supported: true,
    open_at_login_requires_approval: false,
    auto_update_enabled: true,
    update: {
      state: 'idle',
      current_version: '2.1.1',
      latest_version: null,
      release_notes: '',
      release_url: null,
      published_at: null,
      progress: 0,
      downloaded_bytes: 0,
      total_bytes: 0,
      error: null,
      error_code: null,
      checked_at: null,
      can_install: false,
    },
    focus: { state: 'idle', default_minutes: 25, today_rounds: 1, today_focus_minutes: 25 },
    break_reminder: { enabled: true, phase: 'running', accumulated_seconds: 300, due_in_seconds: 900 },
    rhythm: { enabled: true, phase: 'afternoon', target_ct: 4600, brightness_cap: 100, curve: [{ minute: 0, ct: 2800 }, { minute: 1440, ct: 2800 }] },
    ble: { enabled: true, paused: false, discovered_devices: [] },
    light_groups: [],
    group_devices: [],
  }, overrides);
}

test('app.js sliders prevent dragging leaks, separate dispBright keys, redraw SVG live, and commit rhythm time on change', async () => {
  let stateObj = makeBaseState();
  const requests = [];
  const h = createDomTestHarness('index.html', 'app.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ url, method: opts.method || 'GET', body });
    if (url === '/api/state') return response(stateObj);
    if (url === '/api/config' && body) Object.assign(stateObj, body);
    if (url === '/api/display_brightness' && body) stateObj.last_display_brightness = body.brightness;
    return response({ ok: true, state: stateObj });
  });
  await h.flushMicrotasks();
  requests.length = 0;

  // 1. lampMinRange input followed by lampMaxRange input+change must NOT leak dragging.lampMin
  const lampMin = h.doc.getElementById('lampMinRange');
  const lampMax = h.doc.getElementById('lampMaxRange');
  lampMin.value = '30';
  lampMin.dispatchEvent({ type: 'input' });
  lampMax.value = '80';
  lampMax.dispatchEvent({ type: 'input' });
  lampMax.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
  assert.ok(requests.some(r => r.url === '/api/config' && r.body.min_brightness === 30 && r.body.max_brightness === 80));

  // Verify __lbRefresh triggers GET /api/state (not stuck deferred due to leaked dragging.*)
  const beforeRef = requests.filter(r => r.url === '/api/state').length;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(requests.filter(r => r.url === '/api/state').length, beforeRef + 1);

  // 2. dispMinRange + dispMaxRange live SVG curve update + no leak
  const dispMin = h.doc.getElementById('dispMinRange');
  const dispMax = h.doc.getElementById('dispMaxRange');
  const dispSvg = h.doc.getElementById('displayCurveSvg');
  dispSvg.innerHTML = '';
  dispMin.value = '25';
  dispMin.dispatchEvent({ type: 'input' });
  assert.match(dispSvg.innerHTML, /polyline/);
  dispMax.value = '85';
  dispMax.dispatchEvent({ type: 'input' });
  dispMax.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
  assert.ok(requests.some(r => r.url === '/api/config' && r.body.display_min_brightness === 25 && r.body.display_max_brightness === 85));

  const beforeDispRef = requests.filter(r => r.url === '/api/state').length;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(requests.filter(r => r.url === '/api/state').length, beforeDispRef + 1);

  // 3. homeDisplayBrightSlider commits cleanly, #homeDisplayAutoSwitch toggles display_auto_brightness_enabled, and #goDisplayTabBtn opens #curveSection
  requests.length = 0;
  const homeDispAuto = h.doc.getElementById('homeDisplayAutoSwitch');
  assert.equal(homeDispAuto.checked, true);
  assert.equal(h.doc.getElementById('homeDisplayModeNote').textContent, '跟随环境光');
  homeDispAuto.checked = false;
  homeDispAuto.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
  assert.ok(requests.some(r => r.url === '/api/config' && r.body.display_auto_brightness_enabled === false));
  assert.equal(h.doc.getElementById('homeDisplayModeNote').textContent, '手动控制');
  homeDispAuto.checked = true;
  homeDispAuto.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('homeDisplayModeNote').textContent, '跟随环境光');

  requests.length = 0;
  const homeDisp = h.doc.getElementById('homeDisplayBrightSlider');
  homeDisp.value = '44';
  homeDisp.dispatchEvent({ type: 'input' });
  await h.flushAllTimers();
  const dispPosts = requests.filter(r => r.url === '/api/display_brightness').map(r => r.body.brightness);
  assert.deepEqual(dispPosts, [44]);

  // #goDisplayTabBtn jumps to devices and auto-opens #curveSection + renders both curves
  assert.equal(h.doc.getElementById('curveSection').open, false);
  h.doc.getElementById('lampCurveSvg').innerHTML = '';
  h.doc.getElementById('displayCurveSvg').innerHTML = '';
  h.doc.getElementById('goDisplayTabBtn').dispatchEvent({ type: 'click' });
  assert.equal(h.doc.getElementById('tab-devices').classList.contains('active'), true);
  assert.equal(h.doc.getElementById('curveSection').open, true);
  assert.match(h.doc.getElementById('lampCurveSvg').innerHTML, /polyline/);
  assert.match(h.doc.getElementById('displayCurveSvg').innerHTML, /polyline/);

  // 4. Rhythm <input type="time"> ignores input and commits on change; range updates curve live
  requests.length = 0;
  const mTime = h.doc.getElementById('rhythmMorningTime');
  mTime.value = '07:45';
  mTime.dispatchEvent({ type: 'input' });
  await h.flushAllTimers();
  assert.equal(requests.filter(r => r.url === '/api/config').length, 0);
  mTime.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
  assert.ok(requests.some(r => r.url === '/api/config' && r.body.rhythm_morning_start === '07:45'));

  const rSvg = h.doc.getElementById('rhythmCurveSvg');
  rSvg.innerHTML = '';
  const mCt = h.doc.getElementById('rhythmMorningCtRange');
  mCt.value = '5800';
  mCt.dispatchEvent({ type: 'input' });
  assert.match(rSvg.innerHTML, /polyline/);
  mCt.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
});

test('app.js focus custom input, conditional chips, legacy group fallback & openAtLogin work', async () => {
  let stateObj = makeBaseState({
    focus_light_enabled: false,
    focus_auto_rest: false,
    focus: { state: 'idle', default_minutes: 50, today_rounds: 0, today_focus_minutes: 0 },
    group_devices: [{ did: '2', name: 'Desk Lamp', enabled: true }],
    group_sync_enabled: true,
  });
  const requests = [];
  const h = createDomTestHarness('index.html', 'app.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    requests.push({ url, method: opts.method || 'GET', body });
    if (url === '/api/state') return response(stateObj);
    if (url === '/api/config' && body) {
      Object.assign(stateObj, body);
      if (body.focus_default_minutes != null) stateObj.focus.default_minutes = body.focus_default_minutes;
    }
    if (url === '/api/action' && body && body.action === 'toggle_login_item') {
      stateObj.open_at_login = !!body.enabled;
      return response({ ok: true, open_at_login: stateObj.open_at_login, state: stateObj });
    }
    return response({ ok: true, state: stateObj });
  });
  await h.flushMicrotasks();

  // Conditional chips hidden when switches off; #focusDetailsSummary stays accurate
  assert.equal(h.doc.getElementById('focusCtChips').hidden, true);
  assert.equal(h.doc.getElementById('focusRestChips').hidden, true);
  assert.equal(h.doc.getElementById('focusDetailsSummary').textContent, '已关闭 · 已关闭 · 循环');
  assert.equal(h.doc.getElementById('focusCustomMinInput').value, '50');

  // Custom input clamping & Enter commit without double POST
  requests.length = 0;
  const customIn = h.doc.getElementById('focusCustomMinInput');
  customIn.value = '2';
  customIn.dispatchEvent({ type: 'keydown', key: 'Enter' });
  await h.flushMicrotasks();
  assert.equal(customIn.value, '5');
  assert.equal(requests.filter(r => r.url === '/api/config').length, 1);
  assert.equal(requests.filter(r => r.url === '/api/config')[0].body.focus_default_minutes, 5);
  customIn.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
  assert.equal(requests.filter(r => r.url === '/api/config').length, 1);

  // Legacy group fallback uses grp_default + include_primary: true ("2 盏")
  const grpStrip = h.doc.getElementById('homeGroupStrip');
  assert.equal(grpStrip.hidden, false);
  const cntEl = h.doc.querySelectorAll('#homeGroupStrip .group-inline-count')[0];
  assert.equal(cntEl.textContent, '2 盏');
  const onBtn = h.doc.querySelectorAll('#homeGroupStrip .chip-btn')[0];
  requests.length = 0;
  onBtn.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(requests.some(r => r.url === '/api/action' && r.body.action === 'control_light_group' && r.body.group_id === 'grp_default'));

  // Open at Login switch triggers toggle_login_item
  const loginSw = h.doc.getElementById('openAtLoginSwitch');
  loginSw.checked = true;
  loginSw.dispatchEvent({ type: 'change' });
  await h.flushMicrotasks();
  assert.ok(requests.some(r => r.url === '/api/action' && r.body.action === 'toggle_login_item' && r.body.enabled === true));
  assert.match(h.doc.getElementById('toast').textContent, /已开启登录时自动启动/);
});

test('popover.js brand dashboard entry, focus pill lifecycle, retry .finally() & menu arrow keys work', async () => {
  let stateObj = makeBaseState({
    device_online: false,
  });
  let failStateGet = false;
  const actions = [];
  const h = createDomTestHarness('popover.html', 'popover.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/state') {
      if (failStateGet) throw new Error('network down');
      return response(stateObj);
    }
    if (url === '/api/config' && body) {
      Object.assign(stateObj, body);
      if (body.focus_default_minutes != null) stateObj.focus.default_minutes = body.focus_default_minutes;
    }
    if (url === '/api/action' && body) {
      actions.push(body);
      if (body.action === 'lan_scan') {
        failStateGet = true;
        return response({ ok: true, online: false, found: false, state: stateObj });
      }
      if (body.action === 'focus_start') {
        stateObj.focus.state = 'running';
        stateObj.focus.remaining_seconds = (body.minutes || 25) * 60;
      } else if (body.action === 'focus_pause') {
        stateObj.focus.state = 'paused_manual';
      } else if (body.action === 'focus_resume') {
        stateObj.focus.state = 'running';
      } else if (body.action === 'focus_stop') {
        stateObj.focus.state = 'idle';
      }
    }
    return response({ ok: true, state: stateObj });
  });
  await h.flushMicrotasks();

  // 1. Popover retry .finally() re-enables #popBannerBtn and restores text even if follow-up fetchState fails
  const banBtn = h.doc.getElementById('popBannerBtn');
  banBtn.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.equal(banBtn.disabled, false);
  assert.equal(banBtn.textContent, '重试');
  failStateGet = false;

  // 2. #popBrandBtn (click & Enter) and bottom #footDashBtn open full dashboard (tab: null), and #popGlowOpenBtn sets lamp + lux tooltip
  assert.match(h.doc.getElementById('popGlowOpenBtn').getAttribute('title'), /Lumi Lamp · 环境光 50 lx/);
  h.doc.getElementById('popBrandBtn').dispatchEvent({ type: 'click' });
  h.doc.getElementById('popBrandBtn').dispatchEvent({ type: 'keydown', key: 'Enter' });
  h.doc.getElementById('footDashBtn').dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.equal(actions.filter(a => a.action === 'open_dashboard' && a.tab === null).length, 3);

  // 3. #popFocusPillBtn reflects target/default minutes and cycles idle -> running -> paused -> running -> resting -> stop
  assert.equal(h.doc.getElementById('popFocusLabel').textContent, '专注 25m');
  assert.equal(h.doc.getElementById('popFocusClock').hidden, true);
  assert.equal(h.doc.getElementById('popFocusStopBtn').hidden, true);

  stateObj.focus.target_minutes = 45;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('popFocusLabel').textContent, '专注 45m');

  const focusPill = h.doc.getElementById('popFocusPillBtn');
  focusPill.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(actions.some(a => a.action === 'focus_start' && a.minutes === 45));
  assert.equal(focusPill.getAttribute('aria-pressed'), 'true');
  assert.equal(h.doc.getElementById('popFocusLabel').textContent, '专注');
  assert.equal(h.doc.getElementById('popFocusClock').hidden, false);
  assert.equal(h.doc.getElementById('popFocusClock').textContent, '45:00');
  assert.equal(h.doc.getElementById('popFocusStopBtn').hidden, false);

  focusPill.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(actions.some(a => a.action === 'focus_pause'));
  assert.equal(h.doc.getElementById('popFocusLabel').textContent, '已暂停');

  focusPill.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(actions.some(a => a.action === 'focus_resume'));
  assert.equal(h.doc.getElementById('popFocusLabel').textContent, '专注');

  stateObj.focus.state = 'resting';
  stateObj.focus.rest_remaining_seconds = 290;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('popFocusLabel').textContent, '休息');
  assert.equal(h.doc.getElementById('popFocusClock').textContent, '04:50');

  h.doc.getElementById('popFocusStopBtn').dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(actions.some(a => a.action === 'focus_stop'));
  assert.equal(focusPill.getAttribute('aria-pressed'), 'false');
  assert.equal(h.doc.getElementById('popFocusStopBtn').hidden, true);
  assert.equal(h.doc.getElementById('popFocusLabel').textContent, '专注 45m');

  // 4. More menu ArrowDown / ArrowUp / Escape keyboard navigation
  const moreBtn = h.doc.getElementById('popMoreBtn');
  moreBtn.dispatchEvent({ type: 'click' });
  assert.equal(h.doc.getElementById('popMoreMenu').hidden, false);
  assert.equal(h.doc.activeElement.id, 'moreDashBtn');
  h.doc.dispatchEvent({ type: 'keydown', key: 'ArrowDown' });
  assert.equal(h.doc.activeElement.id, 'moreRulesBtn');
  h.doc.dispatchEvent({ type: 'keydown', key: 'ArrowUp' });
  assert.equal(h.doc.activeElement.id, 'moreDashBtn');
  h.doc.dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.equal(h.doc.getElementById('popMoreMenu').hidden, true);
  assert.equal(h.doc.activeElement.id, 'popMoreBtn');

  // 5. #popMoreBtn ArrowDown opens on first item (#moreDashBtn) and ArrowUp opens on last item (#moreQuitBtn) without double-stepping
  moreBtn.focus();
  moreBtn.dispatchEvent({ type: 'keydown', key: 'ArrowDown' });
  assert.equal(h.doc.getElementById('popMoreMenu').hidden, false);
  assert.equal(h.doc.activeElement.id, 'moreDashBtn');
  h.doc.dispatchEvent({ type: 'keydown', key: 'Escape' });
  assert.equal(h.doc.getElementById('popMoreMenu').hidden, true);
  moreBtn.focus();
  moreBtn.dispatchEvent({ type: 'keydown', key: 'ArrowUp' });
  assert.equal(h.doc.getElementById('popMoreMenu').hidden, false);
  assert.equal(h.doc.activeElement.id, 'moreQuitBtn');
  h.doc.dispatchEvent({ type: 'keydown', key: 'Escape' });
});

test('app.js & popover.js remediations: focus error revert, Enter+change single POST, rhythm invalid time during drag, and bindLiveSlider guard flip', async () => {
  // Part A: app.js focus error revert, Enter+change dedup, rhythm invalid time during drag, and bindLiveSlider guard flip
  let appState = makeBaseState({
    rhythm_morning_start: '07:30',
    focus: { state: 'idle', default_minutes: 25, today_rounds: 0, today_focus_minutes: 0 },
  });
  let failConfig = false;
  let resolveSlowConfig = null;
  const appRequests = [];
  const appH = createDomTestHarness('index.html', 'app.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    appRequests.push({ url, method: opts.method || 'GET', body });
    if (url === '/api/state') return response(appState);
    if (url === '/api/config') {
      if (resolveSlowConfig) {
        const p = new Promise(r => { resolveSlowConfig.fn = r; });
        return p;
      }
      if (failConfig) return response({ ok: false, error: 'config rejected' }, 500);
      Object.assign(appState, body);
      if (body && body.focus_default_minutes != null) appState.focus.default_minutes = body.focus_default_minutes;
    }
    return response({ ok: true, state: appState });
  });
  await appH.flushMicrotasks();

  // A1. Enter followed synchronously by change while saveConfig is in-flight sends only 1 POST
  appRequests.length = 0;
  resolveSlowConfig = { fn: null };
  const customIn = appH.doc.getElementById('focusCustomMinInput');
  customIn.focus();
  customIn.value = '67';
  customIn.dispatchEvent({ type: 'keydown', key: 'Enter' });
  // Synchronous blur->change before async saveConfig resolves
  customIn.dispatchEvent({ type: 'change' });
  await appH.flushMicrotasks();
  assert.equal(appRequests.filter(r => r.url === '/api/config').length, 1);
  assert.equal(appRequests.filter(r => r.url === '/api/config')[0].body.focus_default_minutes, 67);
  resolveSlowConfig.fn(response({ ok: true, state: Object.assign(appState, { focus: { state: 'idle', default_minutes: 67, today_rounds: 0, today_focus_minutes: 0 } }) }));
  resolveSlowConfig = null;
  await appH.flushMicrotasks();
  assert.equal(appRequests.filter(r => r.url === '/api/config').length, 1);

  // A2. Focus duration saveConfig error reverts both custom input & preset clock back to server state (25:00)
  appState.focus.default_minutes = 25;
  appH.win.__lbRefresh();
  await appH.flushMicrotasks();
  failConfig = true;
  customIn.focus();
  customIn.value = '67';
  customIn.dispatchEvent({ type: 'change' });
  await appH.flushMicrotasks();
  assert.equal(appH.doc.getElementById('focusClockVal').textContent, '25:00');
  assert.equal(customIn.value, '');

  const preset45 = appH.doc.querySelectorAll('#focusPresetRow [data-focus-min="45"]')[0];
  preset45.dispatchEvent({ type: 'click' });
  await appH.flushMicrotasks();
  assert.equal(appH.doc.getElementById('focusClockVal').textContent, '25:00');
  assert.equal(preset45.classList.contains('active'), false);
  failConfig = false;

  // A3. Rhythm <input type="time"> invalid value restored while dragging.rhythmStage === true
  appRequests.length = 0;
  const mCt = appH.doc.getElementById('rhythmMorningCtRange');
  const mTime = appH.doc.getElementById('rhythmMorningTime');
  mCt.value = '5600';
  mCt.dispatchEvent({ type: 'input' }); // sets dragging.rhythmStage = true
  mTime.value = '';
  mTime.dispatchEvent({ type: 'change' });
  assert.equal(mTime.value, '07:30');
  mCt.dispatchEvent({ type: 'change' });
  await appH.flushMicrotasks();
  assert.ok(appRequests.some(r => r.url === '/api/config' && r.body.rhythm_morning_start === '07:30'));

  // A4. app.js bindLiveSlider mid-drag guard() flip clears debounce + dragging & avoids committing to off lamp
  appRequests.length = 0;
  const lampBright = appH.doc.getElementById('lampBrightSlider');
  lampBright.value = '33';
  lampBright.dispatchEvent({ type: 'input' });
  appState.last_known_power = false; // guard() becomes false mid-drag
  lampBright.dispatchEvent({ type: 'change' });
  await appH.flushAllTimers();
  assert.equal(appRequests.filter(r => r.url === '/api/brightness').length, 0);
  const stateCallsBefore = appRequests.filter(r => r.url === '/api/state').length;
  appH.win.__lbRefresh();
  await appH.flushMicrotasks();
  assert.equal(appRequests.filter(r => r.url === '/api/state').length, stateCallsBefore + 1);

  // Part B: popover.js slider --pct fill & bindLiveSlider mid-drag guard() flip
  let popState = makeBaseState({
    focus: { state: 'idle', default_minutes: 25, today_rounds: 0, today_focus_minutes: 0 },
  });
  const popRequests = [];
  const popH = createDomTestHarness('popover.html', 'popover.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    popRequests.push({ url, method: opts.method || 'GET', body });
    if (url === '/api/state') return response(popState);
    return response({ ok: true, state: popState });
  });
  await popH.flushMicrotasks();

  // B1. Popover sliders update --pct CSS variable on render & live input
  const popBright = popH.doc.getElementById('popBrightSlider');
  assert.equal(popBright.style['--pct'], '69.7%');
  assert.equal(popH.doc.getElementById('popCtVal').textContent, '4500K');
  popBright.value = '50';
  popBright.dispatchEvent({ type: 'input' });
  assert.match(popBright.style['--pct'], /^49\.5%/);
  popBright.dispatchEvent({ type: 'change' });
  await popH.flushMicrotasks();

  // B2. Popover bindLiveSlider mid-drag guard() flip clears debounce + dragging & avoids committing to off lamp
  popRequests.length = 0;
  popBright.value = '42';
  popBright.dispatchEvent({ type: 'input' });
  popState.last_known_power = false; // guard() flips false before change & timer
  popBright.dispatchEvent({ type: 'change' });
  await popH.flushAllTimers();
  assert.equal(popRequests.filter(r => r.url === '/api/brightness').length, 0);
  const popStatesBefore = popRequests.filter(r => r.url === '/api/state').length;
  popH.win.__lbRefresh();
  await popH.flushMicrotasks();
  assert.equal(popRequests.filter(r => r.url === '/api/state').length, popStatesBefore + 1);

  // B3. Popover bindLiveSlider debounce timer also aborts when guard() flips false without change
  popState.last_known_power = true;
  popRequests.length = 0;
  popBright.value = '55';
  popBright.dispatchEvent({ type: 'input' });
  popState.last_known_power = false;
  await popH.flushAllTimers();
  assert.equal(popRequests.filter(r => r.url === '/api/brightness').length, 0);
  const popStatesBefore2 = popRequests.filter(r => r.url === '/api/state').length;
  popH.win.__lbRefresh();
  await popH.flushMicrotasks();
  assert.equal(popRequests.filter(r => r.url === '/api/state').length, popStatesBefore2 + 1);
});

test('Tier 5 frontend hardening: error reversions, warning preservation, focus retention, double-Enter, and popover menu focus', async () => {
  // 1. app.js slider/rhythm config rejection reverts DOM & summaries, BLE dropdown keeps focus across poll,
  //    double-Enter does not duplicate group, Shift+Tab stays trapped in drawer, and focusStartBtn keeps custom minutes
  let appState = makeBaseState({
    bright_lux_threshold: 100,
    min_brightness: 25,
    max_brightness: 85,
    display_min_brightness: 20,
    display_max_brightness: 90,
    display_max_lux: 400,
    rhythm_morning_start: '07:30',
    rhythm_morning_ct: 5500,
    ble: {
      enabled: true,
      paused: false,
      device_uuid: 'ble-1',
      device_name: 'iPhone',
      unlock_rssi: -60,
      lock_rssi: -80,
      discovered_devices: [{ uuid: 'ble-1', name: 'iPhone', rssi: -55 }],
    },
    ui_devices: [
      { did: '1', name: 'Primary Lamp', model: 'xiaomi.light.bar2', online: true },
      { did: '2', name: 'Desk Lamp', model: 'yeelink.light.lamp4', online: true },
    ],
  });
  let failConfig = false;
  let failAction = false;
  let slowSaveGroup = null;
  const appRequests = [];
  const unhandled = [];
  const onUnhandled = (reason) => unhandled.push(reason);
  process.on('unhandledRejection', onUnhandled);
  try {
    const appH = createDomTestHarness('index.html', 'app.js', async (url, opts = {}) => {
      const body = opts.body ? JSON.parse(opts.body) : null;
      appRequests.push({ url, method: opts.method || 'GET', body });
      if (url === '/api/state') return response(appState);
      if (url === '/api/config') {
        if (failConfig) return response({ ok: false, error: 'rejected' }, 500);
        Object.assign(appState, body);
        if (body && body.focus_default_minutes != null) appState.focus.default_minutes = body.focus_default_minutes;
      }
      if (url === '/api/action') {
        if (failAction) return response({ ok: false, error: 'action failed' }, 500);
        if (body && body.action === 'save_light_group' && slowSaveGroup) {
          const p = new Promise(r => { slowSaveGroup.resolve = r; });
          return p;
        }
        if (body && body.action === 'focus_start') {
          appState.focus.state = 'running';
          appState.focus.total_seconds = (body.minutes || 25) * 60;
          appState.focus.remaining_seconds = appState.focus.total_seconds;
        }
      }
      return response({ ok: true, state: appState });
    });
    await appH.flushMicrotasks();

    // 1a. Client.post sites reject cleanly without unhandledRejection
    failAction = true;
    for (const btnId of ['bleScanBtn', 'bleSetPwBtn', 'bleOpenAxBtn', 'bleOpenBtBtn', 'openLogBtn', 'quitAppBtn']) {
      appH.doc.getElementById(btnId).dispatchEvent({ type: 'click' });
    }
    appH.doc.getElementById('bleDeviceDropdownBtn').dispatchEvent({ type: 'click' });
    const bleOpt = appH.doc.querySelectorAll('#bleDeviceDropdownMenu .ble-opt-btn[data-ble-opt="ble-1"]')[0];
    assert.ok(bleOpt);
    bleOpt.dispatchEvent({ type: 'click' });
    await appH.flushMicrotasks();
    await new Promise(r => setTimeout(r, 20));
    assert.equal(unhandled.length, 0);
    failAction = false;

    // 1b. All 6 config slider/rhythm handlers revert DOM values on /api/config rejection
    failConfig = true;
    const thEl = appH.doc.getElementById('brightThresholdRange');
    thEl.value = '240';
    thEl.dispatchEvent({ type: 'change' });
    const lampMin = appH.doc.getElementById('lampMinRange');
    lampMin.value = '42';
    lampMin.dispatchEvent({ type: 'change' });
    const rTime = appH.doc.getElementById('rhythmMorningTime');
    rTime.value = '09:15';
    rTime.dispatchEvent({ type: 'change' });
    const bleUnlock = appH.doc.getElementById('bleUnlockRssiRange');
    bleUnlock.value = '-45';
    bleUnlock.dispatchEvent({ type: 'change' });
    const dispMin = appH.doc.getElementById('dispMinRange');
    dispMin.value = '40';
    dispMin.dispatchEvent({ type: 'change' });
    const dispPeak = appH.doc.getElementById('dispMaxLuxRange');
    dispPeak.value = '700';
    dispPeak.dispatchEvent({ type: 'change' });
    await appH.flushMicrotasks();
    await appH.flushMicrotasks();
    await appH.flushMicrotasks();

    assert.equal(thEl.value, '100');
    assert.equal(lampMin.value, '25');
    assert.equal(rTime.value, '07:30');
    assert.equal(bleUnlock.value, '-60');
    assert.equal(dispMin.value, '20');
    assert.equal(dispPeak.value, '400');
    assert.match(appH.doc.getElementById('lampRangeSummary').textContent, /100 lx.*85%.*25%/);
    assert.match(appH.doc.getElementById('displayRangeSummary').textContent, /20%.*90%.*400 lx|400 lx.*20%.*90%/);
    failConfig = false;

    // 1c. Open BLE dropdown retains focus across background poll
    const ddBtn = appH.doc.getElementById('bleDeviceDropdownBtn');
    ddBtn.focus();
    appH.doc.getElementById('bleDeviceDropdown').dispatchEvent({ type: 'keydown', key: 'ArrowDown' });
    assert.equal(appH.doc.getElementById('bleDeviceDropdownMenu').hidden, false);
    assert.equal(appH.doc.activeElement.getAttribute('data-ble-opt'), 'ble-1');
    appH.win.__lbRefresh();
    await appH.flushMicrotasks();
    assert.equal(appH.doc.activeElement.getAttribute('data-ble-opt'), 'ble-1');
    appH.doc.getElementById('bleDeviceDropdown').dispatchEvent({ type: 'keydown', key: 'Escape' });

    // 1d. Double-Enter in #groupNameInput sends only 1 save_light_group POST
    appRequests.length = 0;
    slowSaveGroup = { resolve: null };
    appH.doc.getElementById('newLightGroupBtn').dispatchEvent({ type: 'click' });
    const gName = appH.doc.getElementById('groupNameInput');
    gName.value = 'DupTestGroup';
    gName.dispatchEvent({ type: 'keydown', key: 'Enter' });
    gName.dispatchEvent({ type: 'keydown', key: 'Enter' });
    await appH.flushMicrotasks();
    assert.equal(appRequests.filter(r => r.url === '/api/action' && r.body && r.body.action === 'save_light_group').length, 1);
    slowSaveGroup.resolve(response({ ok: true, state: appState }));
    slowSaveGroup = null;
    await appH.flushMicrotasks();

    // 1e. v2.0: #openAutoDrawerBtn opens the 灯具与屏幕 page (rules card) instead of a drawer
    appH.doc.getElementById('openAutoDrawerBtn').dispatchEvent({ type: 'click' });
    assert.equal(appH.doc.getElementById('tab-devices').classList.contains('active'), true);

    // 1f. #focusStartBtn has data-no-busy="true" and starts typed custom minutes directly
    assert.equal(appH.doc.getElementById('focusStartBtn').getAttribute('data-no-busy'), 'true');
    const customIn = appH.doc.getElementById('focusCustomMinInput');
    customIn.value = '50';
    customIn.dispatchEvent({ type: 'change' });
    appH.doc.getElementById('focusStartBtn').dispatchEvent({ type: 'click' });
    await appH.flushMicrotasks();
    assert.ok(appRequests.some(r => r.url === '/api/action' && r.body && r.body.action === 'focus_start' && r.body.minutes === 50));

    // 2. Popover: #popRestoreBtn / #popBreakStrip, power warning preservation, and menu buttons keep data-no-busy="true" & focus
    const popState = makeBaseState({
      manual_brightness_override: true,
      break_reminder: { enabled: true, phase: 'resting', rest_remaining_seconds: 18 },
    });
    const popActions = [];
    const popH = createDomTestHarness('popover.html', 'popover.js', async (url, opts = {}) => {
      const body = opts.body ? JSON.parse(opts.body) : null;
      if (url === '/api/state') return response(popState);
      if (url === '/api/power') {
        popState.last_known_power = !!body.power_on;
        return response({ ok: true, warning: '部分灯具未响应 (1/2)', state: popState });
      }
      if (url === '/api/action' && body) {
        popActions.push(body);
        if (body.action === 'restore_lamp_auto') popState.manual_brightness_override = false;
        if (body.action === 'break_skip') popState.break_reminder.phase = 'running';
      }
      if (url === '/api/config' && body) Object.assign(popState, body);
      return response({ ok: true, state: popState });
    });
    await popH.flushMicrotasks();

    // 2a. Popover warning toast preserved & #popRestoreBtn / #popBreakStrip work
    assert.equal(popH.doc.getElementById('popPowerLabel').textContent, '已开');
    assert.equal(popH.doc.getElementById('popRestoreBtn').hidden, false);
    assert.equal(popH.doc.getElementById('popBreakStrip').hidden, false);
    popH.doc.getElementById('popRestoreBtn').dispatchEvent({ type: 'click' });
    popH.doc.getElementById('popBreakSkipBtn').dispatchEvent({ type: 'click' });
    await popH.flushMicrotasks();
    assert.ok(popActions.some(a => a.action === 'restore_lamp_auto'));
    assert.ok(popActions.some(a => a.action === 'break_skip'));
    assert.equal(popH.doc.getElementById('popRestoreBtn').hidden, true);
    assert.equal(popH.doc.getElementById('popBreakStrip').hidden, true);

    popH.doc.getElementById('popPowerBtn').dispatchEvent({ type: 'click' });
    await popH.flushMicrotasks();
    assert.equal(popH.doc.getElementById('popToast').textContent, '部分灯具未响应 (1/2)');
    assert.equal(popH.doc.getElementById('popPowerLabel').textContent, '已关');

    // 2b. #popMoreMenu theme & lang buttons retain data-no-busy="true" and focus
    for (const id of ['popBrandBtn', 'moreBleRoleSwitchBtn', 'moreThemeBtn', 'moreLangBtn', 'moreQuitBtn', 'popGlowOpenBtn', 'popGuardOpenBtn']) {
      assert.equal(popH.doc.getElementById(id).getAttribute('data-no-busy'), 'true');
    }
    assert.equal(popH.doc.getElementById('moreBleRoleSwitchBtn').hidden, true);
    popState.ble = {
      enabled: true,
      paused: false,
      device_uuid: 'ble-1',
      backup_device_uuid: 'ble-2',
      session_device_role: 'primary',
    };
    popH.win.__lbRefresh();
    await popH.flushMicrotasks();
    assert.equal(popH.doc.getElementById('moreBleRoleSwitchBtn').hidden, false);
    assert.equal(popH.doc.getElementById('moreBleRoleSwitchBtn').textContent, '本轮切至备用设备');
    popH.doc.getElementById('popMoreBtn').dispatchEvent({ type: 'click' });
    const themeBtn = popH.doc.getElementById('moreThemeBtn');
    themeBtn.focus();
    themeBtn.dispatchEvent({ type: 'click' });
    await popH.flushMicrotasks();
    assert.equal(popH.doc.activeElement.id, 'moreThemeBtn');
  } finally {
    process.off('unhandledRejection', onUnhandled);
  }
});

test('Backup BLE device dropdown selects, blocks duplicate primary, unbinds, retains focus, and renders takeover UI', async () => {
  const bleState = makeBaseState({
    pending_dashboard_tab: 'lighting',
    ble: {
      enabled: true,
      paused: false,
      device_uuid: 'ble-1',
      device_name: 'HUAWEI Pura 70 Pro',
      backup_device_uuid: null,
      backup_device_name: null,
      active_device_role: 'primary',
      active_device_uuid: 'ble-1',
      active_device_name: 'HUAWEI Pura 70 Pro',
      bluetooth_state: 'poweredOn',
      connection_mode: 'active',
      rssi: -52,
      discovered_devices: [
        { uuid: 'ble-1', name: 'HUAWEI Pura 70 Pro', rssi: -52 },
        { uuid: 'ble-2', name: 'Apple Watch', rssi: -61 },
      ],
      stage_signal: { detected: true, status: 'detected', rssi: -52, active_role: 'primary', active_device_name: 'HUAWEI Pura 70 Pro' },
      stage_presence: { nearby: true, status: 'nearby' },
      stage_unlock_ready: { ready: true, prereqs_ok: true, status: 'conditions_met' },
      stage_unlock_result: { status: 'idle' },
    },
  });
  const postedActions = [];
  const postedConfigs = [];
  const h = createDomTestHarness('index.html', 'app.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/state') return response(bleState);
    if (url === '/api/config' && body) {
      postedConfigs.push(body);
      if ('ble_approach_delay' in body) {
        bleState.ble.approach_delay = body.ble_approach_delay;
      }
      return response({ ok: true, state: bleState });
    }
    if (url === '/api/action' && body) {
      postedActions.push(body);
      if (body.action === 'clear_pending_tab') {
        bleState.pending_dashboard_tab = null;
      } else if (body.action === 'ble_set_session_role') {
        bleState.ble.session_device_role = body.role === 'backup' ? 'backup' : 'primary';
        bleState.ble.manual_backup_override = (body.role === 'backup');
      } else if (body.action === 'ble_select_device' && body.slot === 'backup') {
        if (!body.uuid) {
          bleState.ble.backup_device_uuid = null;
          bleState.ble.backup_device_name = null;
        } else {
          bleState.ble.backup_device_uuid = body.uuid;
          bleState.ble.backup_device_name = body.name;
        }
      }
    }
    return response({ ok: true, state: bleState });
  });
  await h.flushMicrotasks();

  // Regression: pending_dashboard_tab activates tab cleanly without throwing before render completes
  assert.ok(postedActions.some(a => a.action === 'clear_pending_tab'));
  assert.equal(h.doc.getElementById('tab-lighting').classList.contains('active'), true);

  // Primary active without backup keeps #bleActiveRolePill and #bleSwitchSessionRoleBtn hidden
  assert.equal(h.doc.getElementById('bleActiveRolePill').hidden, true);
  assert.equal(h.doc.getElementById('bleSwitchSessionRoleBtn').hidden, true);

  // Open backup dropdown via keyboard -> skips disabled primary (ble-1) and focuses ble-2
  const bakBtn = h.doc.getElementById('bleBackupDeviceDropdownBtn');
  bakBtn.focus();
  h.doc.getElementById('bleBackupDeviceDropdown').dispatchEvent({ type: 'keydown', key: 'ArrowDown' });
  assert.equal(h.doc.getElementById('bleBackupDeviceDropdownMenu').hidden, false);
  const priInBak = h.doc.querySelectorAll('#bleBackupDeviceDropdownMenu .ble-opt-btn[data-ble-opt="ble-1"]')[0];
  assert.equal(priInBak.disabled, true);
  assert.match(priInBak.children.map(c => c.textContent).join(' '), /已设为主设备/);
  assert.equal(h.doc.activeElement.getAttribute('data-ble-opt'), 'ble-2');

  // Retains focus across background poll refresh
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.activeElement.getAttribute('data-ble-opt'), 'ble-2');

  // Select ble-2 as backup
  const bakOpt = h.doc.querySelectorAll('#bleBackupDeviceDropdownMenu .ble-opt-btn[data-ble-opt="ble-2"]')[0];
  bakOpt.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(postedActions.some(a => a.action === 'ble_select_device' && a.slot === 'backup' && a.uuid === 'ble-2'));
  assert.ok(h.doc.getElementById('bleBackupDeviceSelect').children.some(o => o.value === 'ble-2' && o.selected === true));
  assert.equal(h.doc.getElementById('bleBackupDeviceDropdownLabel').textContent, 'Apple Watch');
  assert.equal(h.doc.getElementById('bleActiveRolePill').hidden, false);
  assert.equal(h.doc.getElementById('bleActiveRolePill').textContent, '主设备在线');
  assert.equal(h.doc.getElementById('bleSwitchSessionRoleBtn').hidden, false);
  assert.equal(h.doc.getElementById('bleSwitchSessionRoleBtn').textContent, '切至备用设备');

  // Click #bleSwitchSessionRoleBtn -> switches to manual backup override
  h.doc.getElementById('bleSwitchSessionRoleBtn').dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(postedActions.some(a => a.action === 'ble_set_session_role' && a.role === 'backup'));
  assert.equal(h.doc.getElementById('bleActiveRolePill').textContent, '已切至备用设备');
  assert.equal(h.doc.getElementById('bleSwitchSessionRoleBtn').textContent, '恢复主设备优先');
  h.doc.getElementById('bleSwitchSessionRoleBtn').dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(postedActions.some(a => a.action === 'ble_set_session_role' && a.role === 'auto'));
  delete bleState.ble.session_device_role;
  delete bleState.ble.manual_backup_override;

  // Approach delay chip saves ble_approach_delay (1s and 3s)
  const appChip1 = h.doc.querySelectorAll('#bleApproachDelayChips [data-val="1"]')[0];
  assert.ok(appChip1, 'missing 1s approach delay chip');
  appChip1.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(postedConfigs.some(c => c.ble_approach_delay === 1));
  assert.equal(appChip1.classList.contains('active'), true);

  const appChip3 = h.doc.querySelectorAll('#bleApproachDelayChips [data-val="3"]')[0];
  appChip3.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(postedConfigs.some(c => c.ble_approach_delay === 3));
  assert.equal(appChip3.classList.contains('active'), true);

  // Switch active_device_role to backup -> header name, role pill, and Stage 1 diagnostic reflect backup takeover
  bleState.ble.active_device_role = 'backup';
  bleState.ble.active_device_uuid = 'ble-2';
  bleState.ble.active_device_name = 'Apple Watch';
  bleState.ble.rssi = -59;
  bleState.ble.stage_signal = { detected: true, status: 'detected', rssi: -59, active_role: 'backup', active_device_name: 'Apple Watch' };
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('bleSelectedName').textContent, 'Apple Watch');
  assert.equal(h.doc.getElementById('bleActiveRolePill').textContent, '备用设备接管中');
  assert.match(h.doc.getElementById('bleStage1Val').textContent, /备用设备 Apple Watch.*-59 dBm/);

  // Auto backup caused by primary watch charging/locked shows dedicated role badge
  bleState.ble.session_device_role = 'backup';
  bleState.ble.manual_backup_override = false;
  bleState.ble.auto_backup_reason = 'primary_watch_locked';
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('bleActiveRolePill').textContent, '手表充电/锁表 · 备用接管');
  delete bleState.ble.auto_backup_reason;
  delete bleState.ble.session_device_role;

  // Reopen backup dropdown and click unbind
  h.doc.getElementById('bleBackupDeviceDropdownBtn').dispatchEvent({ type: 'click' });
  const unbindOpt = h.doc.querySelectorAll('#bleBackupDeviceDropdownMenu .ble-opt-btn[data-ble-opt="__unbind__"]')[0];
  assert.ok(unbindOpt);
  unbindOpt.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(postedActions.some(a => a.action === 'ble_select_device' && a.slot === 'backup' && a.uuid === ''));
  assert.match(h.doc.getElementById('bleBackupDeviceDropdownLabel').textContent, /未设置备用蓝牙设备/);

  // Regression: nav tab clicks work across all tabs and close any open primary/backup BLE dropdown
  for (const tabName of ['rhythm', 'devices', 'settings', 'proximity']) {
    const navBtn = h.doc.querySelectorAll(`.nav-btn[data-tab="${tabName}"]`)[0];
    assert.ok(navBtn, `missing nav button for ${tabName}`);
    navBtn.dispatchEvent({ type: 'click' });
    assert.equal(h.doc.getElementById(`tab-${tabName}`).classList.contains('active'), true);
  }
  h.doc.getElementById('bleBackupDeviceDropdownBtn').dispatchEvent({ type: 'click', stopPropagation() {} });
  assert.equal(h.doc.getElementById('bleBackupDeviceDropdownMenu').hidden, false);
  h.doc.querySelectorAll('.nav-btn[data-tab="lighting"]')[0].dispatchEvent({ type: 'click' });
  assert.equal(h.doc.getElementById('tab-lighting').classList.contains('active'), true);
  assert.equal(h.doc.getElementById('bleBackupDeviceDropdownMenu').hidden, true);
});

test('Mijia Sign Out button toggles visibility, clears state/drafts, and renders QR loading/error states', async () => {
  const mijiaState = makeBaseState({
    has_credentials: true,
    did: 'lamp-1',
    qr_login_status: 'idle',
    ui_devices: [{ did: 'lamp-1', name: '挂灯', model: 'xiaomi.light.bar2', model_label: '米家显示器挂灯2', category: 'lightbar', online: true }],
  });
  const postedActions = [];
  const h = createDomTestHarness('index.html', 'app.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/state') return response(mijiaState);
    if (url === '/api/action' && body) {
      postedActions.push(body);
      if (body.action === 'mijia_logout') {
        mijiaState.has_credentials = false;
        mijiaState.did = null;
        mijiaState.ui_devices = [];
        mijiaState.light_groups = [];
        mijiaState.qr_login_status = 'idle';
      }
    }
    return response({ ok: true, state: mijiaState });
  });
  await h.flushMicrotasks();

  const logoutBtn = h.doc.getElementById('mijiaLogoutBtn');
  assert.equal(logoutBtn.hidden, false);
  assert.equal(h.doc.getElementById('qrStartBtn').textContent, '重新扫码');
  assert.equal(h.doc.getElementById('mijiaAccountSub').textContent, '已登录米家账号');

  // Open group composer first to confirm Sign Out also closes stale group draft cleanly
  h.doc.getElementById('newLightGroupBtn').dispatchEvent({ type: 'click' });
  assert.equal(h.doc.getElementById('groupComposerBox').hidden, false);

  logoutBtn.dispatchEvent({ type: 'click' });
  await h.flushMicrotasks();
  assert.ok(postedActions.some(a => a.action === 'mijia_logout'));
  assert.equal(logoutBtn.hidden, true);
  assert.equal(h.doc.getElementById('qrStartBtn').textContent, '扫码登录米家');
  assert.equal(h.doc.getElementById('mijiaAccountSub').textContent, '尚未登录米家账号');
  assert.equal(h.doc.getElementById('groupComposerBox').hidden, true);
  assert.match(h.doc.getElementById('toast').textContent, /已退出米家账号/);

  // QR loading & error states show #qrFlowBox cleanly
  mijiaState.qr_login_status = 'loading';
  mijiaState.qr_data_url = null;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('qrFlowBox').hidden, false);
  assert.match(h.doc.getElementById('qrStatusText').textContent, /生成米家登录二维码/);

  mijiaState.qr_login_status = 'error';
  mijiaState.qr_error = '扫码超时';
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('qrFlowBox').hidden, false);
  assert.equal(h.doc.getElementById('qrImage').hidden, true);
  assert.equal(h.doc.getElementById('qrStatusText').textContent, '扫码超时');
});





test('Keychain password saved but unreadable after app update shows re-save state in app.js and popover.js', async () => {
  const bleUnreadable = {
    enabled: true,
    paused: false,
    native_available: true,
    device_uuid: 'mock-ble-uuid-001',
    device_name: 'iPhone',
    bluetooth_state: 'poweredOn',
    auto_unlock_enabled: true,
    has_password: true,
    password_readable: false,
    accessibility_trusted: true,
    discovered_devices: [],
    stage_signal: { detected: true, rssi: -50, status: 'detected' },
    stage_presence: { nearby: true, status: 'nearby' },
    stage_unlock_ready: {
      ready: false, prereqs_ok: false, status: 'keychain_access_denied',
      blocking_reasons: ['keychain_access_denied'],
    },
    stage_unlock_result: { status: 'failed', failure_code: 'keychain_access_denied' },
  };
  const appState = makeBaseState({ ble: bleUnreadable });
  const h = createDomTestHarness('index.html', 'app.js', async (url) => {
    if (url === '/api/state') return response(appState);
    return response({ ok: true, state: appState });
  });
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('blePwBadge').textContent, '需重新保存（应用已更新）');
  assert.ok(h.doc.getElementById('blePwBadge').classList.contains('warn'));
  assert.equal(h.doc.getElementById('blePwResaveHint').hidden, false);
  assert.equal(h.doc.getElementById('bleSetPwBtn').textContent, '更新密码…');
  assert.match(h.doc.getElementById('bleStage3Val').textContent, /无法读取已保存的解锁密码/);

  // Re-saved: readable again -> normal saved badge, hint hidden
  appState.ble = Object.assign({}, bleUnreadable, {
    password_readable: true,
    stage_unlock_ready: { ready: true, prereqs_ok: true, status: 'conditions_met', blocking_reasons: [] },
  });
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('blePwBadge').textContent, '已保存');
  assert.equal(h.doc.getElementById('blePwResaveHint').hidden, true);

  // Older backend without the field must keep the old "saved" rendering
  appState.ble = Object.assign({}, bleUnreadable);
  delete appState.ble.password_readable;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('blePwBadge').textContent, '已保存');
  assert.equal(h.doc.getElementById('blePwResaveHint').hidden, true);

  const popState = makeBaseState({ ble: bleUnreadable, language: 'en', resolved_language: 'en' });
  const p = createDomTestHarness('popover.html', 'popover.js', async (url) => {
    if (url === '/api/state') return response(popState);
    return response({ ok: true, state: popState });
  });
  await p.flushMicrotasks();
  assert.equal(p.doc.getElementById('popBanner').hidden, false);
  assert.match(p.doc.getElementById('popBannerText').textContent, /Lumi was updated/);
});

test('v2.0 Popover two-gradient-card (光感 / 随身): #popGlowOpenBtn, #popGuardCard, #popBlePauseBtn & quick BLE actions', async () => {
  const popState = makeBaseState({
    did: null,
    primary_device: null,
    ble: {
      enabled: true,
      paused: false,
      device_uuid: null,
      device_name: null,
      backup_device_uuid: null,
      backup_device_name: null,
      auto_unlock_enabled: false,
      auto_lock_enabled: false,
      lock_delay: 5,
      discovered_devices: [],
    },
  });
  const actions = [];
  const configs = [];
  const p = createDomTestHarness('popover.html', 'popover.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/state') return response(popState);
    if (url === '/api/config' && body) {
      configs.push(body);
      if ('ble_enabled' in body) popState.ble.enabled = !!body.ble_enabled;
      if ('ble_paused' in body) popState.ble.paused = !!body.ble_paused;
      if ('ble_auto_unlock_enabled' in body) popState.ble.auto_unlock_enabled = !!body.ble_auto_unlock_enabled;
      if ('ble_auto_lock_enabled' in body) popState.ble.auto_lock_enabled = !!body.ble_auto_lock_enabled;
      return response({ ok: true, state: popState });
    }
    if (url === '/api/action' && body) {
      actions.push(body);
      return response({ ok: true, state: popState });
    }
    return response({ ok: true, state: popState });
  });
  await p.flushMicrotasks();

  // 1. Unbound primary lamp shows 未连接; unbound BLE device shows 未绑定, hollow dot, and friendly prompt
  assert.equal(p.doc.getElementById('popPowerLabel').textContent, '未连接');
  assert.equal(p.doc.getElementById('popGuardStatusPill').textContent, '未绑定');
  assert.equal(p.doc.getElementById('popGuardStatusDot').classList.contains('is-near'), false);
  assert.match(p.doc.getElementById('popGuardSub').textContent, /手机或手表/);

  // 2. Module open title buttons navigate to lighting & proximity tabs
  p.doc.getElementById('popGlowOpenBtn').dispatchEvent({ type: 'click' });
  p.doc.getElementById('popGuardOpenBtn').dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.ok(actions.some(a => a.action === 'open_dashboard' && a.tab === 'lighting'));
  assert.ok(actions.some(a => a.action === 'open_dashboard' && a.tab === 'proximity'));

  // 3. Bound device with live RSSI + lock delay + nearby state -> solid white dot + 在身边
  popState.did = '1';
  Object.assign(popState.ble, {
    device_uuid: 'ble-phone-1',
    device_name: '随身手机',
    active_device_name: '随身手机',
    rssi: -58,
    auto_unlock_enabled: true,
    auto_lock_enabled: true,
    lock_delay: 5,
    stage_presence: { nearby: true },
  });
  p.win.__lbRefresh();
  await p.flushMicrotasks();
  assert.equal(p.doc.getElementById('popPowerLabel').textContent, '已开');
  assert.equal(p.doc.getElementById('popGuardStatusPill').textContent, '在身边');
  assert.equal(p.doc.getElementById('popGuardStatusDot').classList.contains('is-near'), true);
  assert.match(p.doc.getElementById('popGuardSub').textContent, /随身手机 · -58 dBm · 离开 5 秒后锁屏/);
  assert.equal(p.doc.getElementById('popBleUnlockBtn').getAttribute('aria-pressed'), 'true');
  assert.equal(p.doc.getElementById('popBleLockBtn').getAttribute('aria-pressed'), 'true');

  // 4. 3-state #popBlePauseBtn pill: active BLE -> 暂停 (inactive pill) -> click -> 已暂停 (active pill) -> click -> 在身边
  const pauseBtn = p.doc.getElementById('popBlePauseBtn');
  assert.equal(pauseBtn.textContent, '暂停');
  assert.equal(pauseBtn.getAttribute('aria-pressed'), 'false');

  pauseBtn.dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.deepEqual(configs[configs.length - 1], { ble_paused: true });
  assert.equal(p.doc.getElementById('popGuardStatusPill').textContent, '已暂停');
  assert.equal(p.doc.getElementById('popGuardStatusDot').classList.contains('is-near'), false);
  assert.equal(pauseBtn.textContent, '已暂停');
  assert.equal(pauseBtn.getAttribute('aria-pressed'), 'true');

  pauseBtn.dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.deepEqual(configs[configs.length - 1], { ble_paused: false });
  assert.equal(p.doc.getElementById('popGuardStatusPill').textContent, '在身边');
  assert.equal(pauseBtn.textContent, '暂停');

  // When ble.enabled === false: #popBlePauseBtn shows 开启; clicking enables BLE
  popState.ble.enabled = false;
  p.win.__lbRefresh();
  await p.flushMicrotasks();
  assert.equal(p.doc.getElementById('popGuardStatusPill').textContent, '已关闭');
  assert.equal(pauseBtn.textContent, '开启');
  assert.equal(p.doc.getElementById('popBleUnlockBtn').getAttribute('aria-pressed'), 'false');

  // Clicking #popBleUnlockBtn when BLE is off auto-enables ble_enabled + ble_auto_unlock_enabled
  p.doc.getElementById('popBleUnlockBtn').dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.deepEqual(configs[configs.length - 1], { ble_enabled: true, ble_paused: false, ble_auto_unlock_enabled: true });
  assert.equal(p.doc.getElementById('popBleUnlockBtn').getAttribute('aria-pressed'), 'true');

  // 5. Quick toggle buttons & Lock Now action
  p.doc.getElementById('popBleUnlockBtn').dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.deepEqual(configs[configs.length - 1], { ble_auto_unlock_enabled: false });
  assert.equal(p.doc.getElementById('popBleUnlockBtn').getAttribute('aria-pressed'), 'false');

  p.doc.getElementById('popBleLockBtn').dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.deepEqual(configs[configs.length - 1], { ble_auto_lock_enabled: false });
  assert.equal(p.doc.getElementById('popBleLockBtn').getAttribute('aria-pressed'), 'false');

  actions.length = 0;
  p.doc.getElementById('popBleLockNowBtn').dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.ok(actions.some(a => a.action === 'ble_lock_now'));
});

test('v2.0 Auto-Update UI lifecycle in Dashboard (#aboutCard, #footUpdateBadge) and Popover (#popUpdateBar)', async () => {
  const appState = makeBaseState({
    version: '2.1.1',
    auto_update_enabled: true,
  });
  const appActions = [];
  const appConfigs = [];
  let statePollCount = 0;
  const appH = createDomTestHarness('index.html', 'app.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/state') {
      statePollCount += 1;
      return response(appState);
    }
    if (url === '/api/config' && body) {
      appConfigs.push(body);
      Object.assign(appState, body);
      return response({ ok: true, state: appState });
    }
    if (url === '/api/action' && body) {
      appActions.push(body);
      if (body.action === 'update_check') {
        appState.update = Object.assign({}, appState.update, {
          state: 'available',
          latest_version: '2.2.0',
          total_bytes: 19293798,
          release_notes: '<b>HTML tag literal</b>\n• 修复合盖锁屏',
        });
        return response({ ok: true, update: appState.update });
      }
      if (body.action === 'update_download') {
        appState.update = Object.assign({}, appState.update, {
          state: 'downloading',
          progress: 0.45,
          downloaded_bytes: 8682209,
          total_bytes: 19293798,
        });
        return response({ ok: true, update: appState.update });
      }
      if (body.action === 'update_install') {
        appState.update = Object.assign({}, appState.update, { state: 'installing' });
        return response({ ok: true, update: appState.update });
      }
      return response({ ok: true, state: appState });
    }
    return response({ ok: true, state: appState });
  });
  await appH.flushMicrotasks();

  // 1. Initial idle state
  assert.equal(appH.doc.getElementById('aboutVersionTag').textContent, 'v2.1.1');
  assert.equal(appH.doc.getElementById('footUpdateBadge').hidden, true);
  assert.equal(appH.doc.getElementById('updateProgressWrap').hidden, true);
  assert.equal(appH.doc.getElementById('updateNotesBox').hidden, true);
  assert.equal(appH.doc.getElementById('updateActionBtn').textContent, '检查更新');
  assert.equal(appH.doc.getElementById('updateActionBtn').disabled, false);
  assert.equal(appH.doc.getElementById('autoUpdateSwitch').checked, true);

  // 2. Toggle #autoUpdateSwitch
  const autoSw = appH.doc.getElementById('autoUpdateSwitch');
  autoSw.checked = false;
  autoSw.dispatchEvent({ type: 'change' });
  await appH.flushMicrotasks();
  assert.deepEqual(appConfigs[appConfigs.length - 1], { auto_update_enabled: false });

  // 3. Click #updateActionBtn in idle -> update_check -> available
  appH.doc.getElementById('updateActionBtn').dispatchEvent({ type: 'click' });
  await appH.flushMicrotasks();
  assert.ok(appActions.some(a => a.action === 'update_check'));
  assert.equal(appH.doc.getElementById('footUpdateBadge').hidden, false);
  assert.equal(appH.doc.getElementById('footUpdateBadge').textContent, 'v2.2.0 新版本');
  assert.equal(appH.doc.getElementById('updateActionBtn').textContent, '下载更新');
  assert.equal(appH.doc.getElementById('updateNotesBox').hidden, false);
  assert.match(appH.doc.getElementById('updateNotesBox').textContent, /<b>HTML tag literal<\/b>/);

  // 4. Click #updateActionBtn in available -> update_download -> downloading with progress bar & 1s polling
  appH.doc.getElementById('updateActionBtn').dispatchEvent({ type: 'click' });
  await appH.flushMicrotasks();
  assert.ok(appActions.some(a => a.action === 'update_download'));
  assert.equal(appH.doc.getElementById('updateProgressWrap').hidden, false);
  assert.equal(appH.doc.getElementById('updateProgressFill').style.width, '45%');
  assert.match(appH.doc.getElementById('updateStatusTitle').textContent, /45%/);
  assert.equal(appH.doc.getElementById('updateActionBtn').disabled, true);

  const fastInterval = appH.intervals.find(it => it.ms === 1000);
  assert.ok(fastInterval, 'app.js must register ~1s update progress poll interval');
  const beforeFastPoll = statePollCount;
  fastInterval.fn();
  await appH.flushMicrotasks();
  assert.equal(statePollCount, beforeFastPoll + 1);

  // 5. Verifying -> Ready (dev mode !can_install vs packaged can_install)
  appState.update.state = 'verifying';
  appH.win.__lbRefresh();
  await appH.flushMicrotasks();
  assert.equal(appH.doc.getElementById('updateProgressWrap').hidden, false);
  assert.equal(appH.doc.getElementById('updateProgressFill').style.width, '100%');
  assert.equal(appH.doc.getElementById('updateActionBtn').disabled, true);

  appState.update.state = 'ready';
  appState.update.can_install = false;
  appH.win.__lbRefresh();
  await appH.flushMicrotasks();
  assert.equal(appH.doc.getElementById('updateActionBtn').textContent, '检查更新');
  assert.equal(appH.doc.getElementById('updateActionBtn').disabled, false);
  assert.match(appH.doc.getElementById('updateStatusSub').textContent, /Lumi\.app/);

  appState.update.can_install = true;
  appH.win.__lbRefresh();
  await appH.flushMicrotasks();
  assert.equal(appH.doc.getElementById('footUpdateBadge').textContent, 'v2.2.0 可安装');
  assert.equal(appH.doc.getElementById('updateActionBtn').textContent, '安装并重启');

  // Clicking #footUpdateBadge navigates to settings tab
  appH.doc.getElementById('footUpdateBadge').dispatchEvent({ type: 'click' });
  await appH.flushAllTimers();
  assert.equal(appH.doc.getElementById('tab-settings').classList.contains('active'), true);

  // Clicking #updateActionBtn when ready && can_install posts update_install -> installing (disabled)
  appH.doc.getElementById('updateActionBtn').dispatchEvent({ type: 'click' });
  await appH.flushMicrotasks();
  assert.ok(appActions.some(a => a.action === 'update_install'));
  assert.equal(appH.doc.getElementById('updateActionBtn').disabled, true);

  // 6. Error state shows u.error and re-enables 检查更新
  appState.update = Object.assign({}, appState.update, {
    state: 'error',
    error: '无法连接 GitHub，请检查网络',
    error_code: 'network',
  });
  appH.win.__lbRefresh();
  await appH.flushMicrotasks();
  assert.equal(appH.doc.getElementById('updateStatusSub').textContent, '无法连接 GitHub，请检查网络');
  assert.equal(appH.doc.getElementById('updateActionBtn').textContent, '检查更新');
  assert.equal(appH.doc.getElementById('updateActionBtn').disabled, false);

  // 7. Popover #popUpdateBar visibility & actions across update states
  const popState = makeBaseState({ version: '2.1.1' });
  const popActions = [];
  const popH = createDomTestHarness('popover.html', 'popover.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/state') return response(popState);
    if (url === '/api/action' && body) {
      popActions.push(body);
      if (body.action === 'update_install') {
        popState.update.state = 'installing';
        return response({ ok: true, update: popState.update });
      }
      return response({ ok: true, state: popState });
    }
    return response({ ok: true, state: popState });
  });
  await popH.flushMicrotasks();

  assert.equal(popH.doc.getElementById('popUpdateBar').hidden, true);

  popState.update = Object.assign({}, popState.update, {
    state: 'downloading',
    latest_version: '2.2.0',
    progress: 0.6,
  });
  popH.win.__lbRefresh();
  await popH.flushMicrotasks();
  assert.equal(popH.doc.getElementById('popUpdateBar').hidden, false);
  assert.match(popH.doc.getElementById('popUpdateText').textContent, /v2\.2\.0.*60%/);
  assert.equal(popH.doc.getElementById('popUpdateBtn').textContent, '查看更新');
  popH.doc.getElementById('popUpdateBtn').dispatchEvent({ type: 'click' });
  await popH.flushMicrotasks();
  assert.ok(popActions.some(a => a.action === 'open_dashboard' && a.tab === 'settings'));

  popActions.length = 0;
  popState.update = Object.assign({}, popState.update, {
    state: 'ready',
    latest_version: '2.2.0',
    can_install: true,
  });
  popH.win.__lbRefresh();
  await popH.flushMicrotasks();
  assert.equal(popH.doc.getElementById('popUpdateBar').hidden, false);
  assert.equal(popH.doc.getElementById('popUpdateBtn').textContent, '安装并重启');
  popH.doc.getElementById('popUpdateBtn').dispatchEvent({ type: 'click' });
  await popH.flushMicrotasks();
  assert.ok(popActions.some(a => a.action === 'update_install'));
});

test('Single-page 随身 consolidation, secondary menu collapsed defaults, smart bleAuth/bleBackup open, and zh/en summaries', async () => {
  // 1. All-ready BLE state without backup device -> EVERY secondary menu stays collapsed on initial load
  const readyState = makeBaseState({
    lan_configured: true,
    clamshell_mode_enabled: false,
    auto_lan_only: true,
    block_remote_unlock: true,
    min_brightness: 25,
    max_brightness: 85,
    display_min_brightness: 20,
    display_max_brightness: 90,
    focus_light_enabled: true,
    focus_target_ct: 5000,
    focus_auto_rest: true,
    focus_rest_minutes: 5,
    focus_auto_cycle: true,
    break_duration_seconds: 20,
    cue_daytime_glow_enabled: true,
    ble: {
      enabled: true,
      paused: false,
      device_uuid: 'ble-1',
      device_name: 'iPhone',
      backup_device_uuid: null,
      backup_device_name: null,
      bluetooth_state: 'poweredOn',
      auto_unlock_enabled: true,
      auto_lock_enabled: true,
      has_password: true,
      password_readable: true,
      accessibility_trusted: true,
      sleep_display_on_lock: true,
      pause_now_playing: true,
      passive_mode: false,
      unlock_rssi: -60,
      lock_rssi: -80,
      approach_delay: 1,
      lock_delay: 5,
      signal_timeout: 60,
      discovered_devices: [],
    },
  });
  const h = createDomTestHarness('index.html', 'app.js', async (url) => {
    if (url === '/api/state') return response(readyState);
    return response({ ok: true, state: readyState });
  });
  await h.flushMicrotasks();

  for (const id of [
    'focusSecMenu',
    'breakSecMenu',
    'rhythmStagesDetails',
    'mijiaDiagMenu',
    'advRulesMenu',
    'curveSection',
    'bleBackupMenu',
    'bleMoreActionsMenu',
    'bleAuthCard',
    'bleDiagDetails',
    'bleAdvTimingMenu',
  ]) {
    assert.equal(h.doc.getElementById(id).open, false, `Expected #${id} collapsed on ready initial load`);
  }

  // Verify live Chinese summaries
  assert.equal(h.doc.getElementById('bleAuthReadyBadge').textContent, '✓ 已就绪');
  assert.equal(h.doc.getElementById('bleAuthReadyBadge').classList.contains('ok'), true);
  assert.equal(h.doc.getElementById('focusDetailsSummary').textContent, '5000K · 休息 5 分钟 · 循环');
  assert.equal(h.doc.getElementById('breakDetailsSummary').textContent, '看远处 20 秒 · 微光开启');
  assert.equal(h.doc.getElementById('mijiaDiagSummary').textContent, '局域网 · 在线');
  assert.equal(h.doc.getElementById('advRulesSummary').textContent, '合盖关灯 · 仅限同局域网 · 远控防亮');
  assert.equal(h.doc.getElementById('curveMenuSummary').textContent, '台灯 25%–85% · 外接屏 20%–90%');
  assert.match(h.doc.getElementById('bleBackupSummary').textContent, /未设置/);
  assert.equal(h.doc.getElementById('bleMoreActionsSummary').textContent, '关闭显示器 · 暂停媒体');
  assert.equal(h.doc.getElementById('bleDiagSummary').textContent, '靠近 -60 dBm · 离开 -80 dBm · 离开 5 秒锁屏');
  assert.equal(h.doc.getElementById('bleAdvTimingSummary').textContent, '确认 1 秒 · 断连 1 分钟');

  // Opening #curveSection fires toggle listener and immediately renders both SVGs
  const lampSvg = h.doc.getElementById('lampCurveSvg');
  const dispSvg = h.doc.getElementById('displayCurveSvg');
  lampSvg.innerHTML = '';
  dispSvg.innerHTML = '';
  const curveSec = h.doc.getElementById('curveSection');
  curveSec.open = true;
  curveSec.dispatchEvent({ type: 'toggle' });
  assert.match(lampSvg.innerHTML, /polyline/);
  assert.match(dispSvg.innerHTML, /polyline/);

  // Deep-link legacy aliases ("proximityAdv", "proximity_adv", "ble_advanced") route to proximity & open #bleDiagDetails
  for (const legacyTab of ['proximityAdv', 'proximity_adv', 'ble_advanced']) {
    h.doc.getElementById('bleDiagDetails').open = false;
    h.win.__lbSelectTab(legacyTab);
    assert.equal(h.doc.getElementById('tab-proximity').classList.contains('active'), true);
    assert.equal(h.doc.getElementById('bleDiagDetails').open, true);
  }

  // Permission revocation transitions #bleAuthCard open automatically & shows banner jump; restoring collapses it
  readyState.ble.accessibility_trusted = false;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('bleAuthReadyBadge').textContent, '待配置');
  assert.equal(h.doc.getElementById('bleAuthReadyBadge').classList.contains('warn'), true);
  assert.equal(h.doc.getElementById('bleAuthCard').open, true);

  // User manually closes #bleAuthCard, then clicks banner action -> opens #bleAuthCard & jumps to proximity
  h.doc.getElementById('bleAuthCard').open = false;
  h.win.__lbSelectTab('lighting');
  assert.equal(h.doc.getElementById('statusBanner').hidden, false);
  h.doc.getElementById('bannerActionBtn').dispatchEvent({ type: 'click' });
  await h.flushAllTimers();
  assert.equal(h.doc.getElementById('tab-proximity').classList.contains('active'), true);
  assert.equal(h.doc.getElementById('bleAuthCard').open, true);

  // Granting Accessibility transitions authReady true -> collapses #bleAuthCard to 1 clean line
  readyState.ble.accessibility_trusted = true;
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  assert.equal(h.doc.getElementById('bleAuthReadyBadge').textContent, '✓ 已就绪');
  assert.equal(h.doc.getElementById('bleAuthCard').open, false);

  // Switch to English -> zero CJK characters in any summary meta
  readyState.language = 'en';
  readyState.resolved_language = 'en';
  h.win.__lbRefresh();
  await h.flushMicrotasks();
  const cjkRe = /[\u4e00-\u9fff]/;
  for (const sumId of [
    'bleAuthReadyBadge',
    'focusDetailsSummary',
    'breakDetailsSummary',
    'mijiaDiagSummary',
    'advRulesSummary',
    'curveMenuSummary',
    'bleBackupSummary',
    'bleMoreActionsSummary',
    'bleDiagSummary',
    'bleAdvTimingSummary',
  ]) {
    const txt = h.doc.getElementById(sumId).textContent;
    assert.ok(txt.length > 0 && !cjkRe.test(txt), `Unexpected CJK in English #${sumId}: ${txt}`);
  }

  // 2. Initial load with backup_device_uuid configured auto-opens #bleBackupMenu ONCE without overriding later user collapse
  const withBackupState = makeBaseState({
    ble: Object.assign({}, readyState.ble, {
      backup_device_uuid: 'ble-2',
      backup_device_name: 'Apple Watch',
    }),
  });
  const h2 = createDomTestHarness('index.html', 'app.js', async () => response(withBackupState));
  await h2.flushMicrotasks();
  assert.equal(h2.doc.getElementById('bleBackupMenu').open, true);
  assert.equal(h2.doc.getElementById('bleBackupSummary').textContent, 'Apple Watch');
  h2.doc.getElementById('bleBackupMenu').open = false;
  h2.win.__lbRefresh();
  await h2.flushMicrotasks();
  assert.equal(h2.doc.getElementById('bleBackupMenu').open, false);
});

test('v2.1.2 Popover displays return_unlock_required banner when online and recovers via lan_scan Retry', async () => {
  const popState = makeBaseState({
    version: '2.1.2',
    device_online: true,
    away_from_lan: false,
    return_unlock_required: true,
    clamshell_closed: false,
    clamshell_mode_enabled: false,
  });
  const actions = [];
  const p = createDomTestHarness('popover.html', 'popover.js', async (url, opts = {}) => {
    const body = opts.body ? JSON.parse(opts.body) : null;
    if (url === '/api/state') return response(popState);
    if (url === '/api/action' && body) {
      actions.push(body);
      if (body.action === 'lan_scan') {
        popState.return_unlock_required = false;
        return response({
          ok: true,
          found: true,
          online: true,
          lan_rpc_unresponsive: false,
          state: popState,
        });
      }
      return response({ ok: true, state: popState });
    }
    return response({ ok: true, state: popState });
  });
  await p.flushMicrotasks();

  // 1. Online + away_from_lan=false + return_unlock_required=true -> shows paused recovery banner in zh & en
  assert.equal(p.doc.getElementById('popBanner').hidden, false);
  assert.match(p.doc.getElementById('popBannerText').textContent, /解锁一次后恢复自动控灯/);
  assert.equal(p.doc.getElementById('popBannerBtn').textContent, '重试');

  popState.language = 'en';
  popState.resolved_language = 'en';
  p.win.__lbRefresh();
  await p.flushMicrotasks();
  assert.match(p.doc.getElementById('popBannerText').textContent, /return to lamp LAN and unlock once/i);
  assert.equal(p.doc.getElementById('popBannerBtn').textContent, 'Retry');

  // 2. Clicking Retry triggers lan_scan and hides #popBanner once return_unlock_required clears
  p.doc.getElementById('popBannerBtn').dispatchEvent({ type: 'click' });
  await p.flushMicrotasks();
  assert.ok(actions.some(a => a.action === 'lan_scan'));
  assert.equal(p.doc.getElementById('popBanner').hidden, true);
});
