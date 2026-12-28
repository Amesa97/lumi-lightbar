import { spawn, execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";

const activeBrowsers = new Set();
let browserCleanupRegistered = false;

function registerBrowserCleanup() {
  if (browserCleanupRegistered) return;
  browserCleanupRegistered = true;
  const cleanupAll = () => {
    for (const b of activeBrowsers) {
      try {
        b._forceSyncCleanup();
      } catch {
        // ignore
      }
    }
  };
  process.once("exit", cleanupAll);
  process.once("SIGINT", () => {
    cleanupAll();
    process.exit(130);
  });
  process.once("SIGTERM", () => {
    cleanupAll();
    process.exit(143);
  });
}

function isExecutable(p) {
  try {
    fs.accessSync(p, fs.constants.X_OK);
    const st = fs.statSync(p);
    return st.isFile() || st.isSymbolicLink();
  } catch {
    return false;
  }
}

function findPlaywrightBuilds(cacheDir, prefix, subPathCandidates) {
  if (!fs.existsSync(cacheDir)) return [];
  let entries = [];
  try {
    entries = fs.readdirSync(cacheDir, { withFileTypes: true });
  } catch {
    return [];
  }
  const matched = entries
    .filter((d) => d.isDirectory() && d.name.startsWith(prefix))
    .map((d) => {
      const revMatch = d.name.match(/(\d+)$/);
      const rev = revMatch ? Number(revMatch[1]) : 0;
      return { name: d.name, rev };
    })
    .sort((a, b) => b.rev - a.rev);

  const results = [];
  for (const item of matched) {
    for (const sub of subPathCandidates) {
      const full = path.join(cacheDir, item.name, sub);
      if (isExecutable(full)) results.push(full);
    }
  }
  return results;
}

export function resolveChromeBinary() {
  const envChrome = process.env.LUMI_CHROME_BIN;
  if (envChrome) {
    if (!isExecutable(envChrome)) {
      throw new Error(`LUMI_CHROME_BIN is set but missing or not executable: ${envChrome}`);
    }
    return envChrome;
  }

  const pwCache = path.join(os.homedir(), "Library/Caches/ms-playwright");
  const linuxPwCache = path.join(os.homedir(), ".cache/ms-playwright");

  for (const cache of [pwCache, linuxPwCache]) {
    const shells = findPlaywrightBuilds(cache, "chromium_headless_shell-", [
      "chrome-headless-shell-mac-arm64/chrome-headless-shell",
      "chrome-headless-shell-mac-x64/chrome-headless-shell",
      "chrome-headless-shell-linux/chrome-headless-shell",
    ]);
    if (shells.length > 0) return shells[0];

    const fullBuilds = findPlaywrightBuilds(cache, "chromium-", [
      "chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
      "chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
      "chrome-linux/chrome",
    ]);
    if (fullBuilds.length > 0) return fullBuilds[0];
  }

  const macApps = [
    "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
    "/Applications/Chromium.app/Contents/MacOS/Chromium",
  ];
  for (const appPath of macApps) {
    if (isExecutable(appPath)) return appPath;
  }

  for (const cmd of ["chrome-headless-shell", "google-chrome", "chromium", "chromium-browser"]) {
    try {
      const resolved = execFileSync("which", [cmd], { encoding: "utf8" }).trim();
      if (resolved && isExecutable(resolved)) return resolved;
    } catch {
      // try next
    }
  }

  return null;
}

export function checkChromeAvailability() {
  const requireChrome = process.env.LUMI_REQUIRE_CHROME === "1";
  const bin = resolveChromeBinary();
  if (!bin) {
    const msg =
      "Headless Chromium not found; set LUMI_CHROME_BIN or install Playwright Chromium to run browser E2E tests.";
    if (requireChrome) {
      throw new Error(`${msg} (LUMI_REQUIRE_CHROME=1)`);
    }
    return { available: false, bin: null, skipReason: msg };
  }
  return { available: true, bin, skipReason: null };
}

const KEY_DEFS = {
  Escape: { key: "Escape", code: "Escape", keyCode: 27 },
  Tab: { key: "Tab", code: "Tab", keyCode: 9 },
  Enter: { key: "Enter", code: "Enter", keyCode: 13 },
  ArrowDown: { key: "ArrowDown", code: "ArrowDown", keyCode: 40 },
  ArrowUp: { key: "ArrowUp", code: "ArrowUp", keyCode: 38 },
  Space: { key: " ", code: "Space", keyCode: 32 },
};

export class CdpPage {
  constructor(browser, { targetId, sessionId, browserContextId }) {
    this.browser = browser;
    this.targetId = targetId;
    this.sessionId = sessionId;
    this.browserContextId = browserContextId;
    this.consoleErrors = [];
    this.pageErrors = [];
    this.http500s = [];
    this.failedRequests = [];
    this._closed = false;

    this._unsubscribe = this.browser._subscribeSession(sessionId, (method, params) => {
      this._onEvent(method, params);
    });
  }

  _onEvent(method, params) {
    if (method === "Runtime.consoleAPICalled") {
      if (params.type === "error" || params.type === "assert") {
        const text = (params.args || [])
          .map((a) => (a.value !== undefined ? String(a.value) : a.description || a.type || ""))
          .join(" ");
        this.consoleErrors.push({
          type: params.type,
          text,
          ts: params.timestamp,
        });
      }
    } else if (method === "Runtime.exceptionThrown") {
      const det = params.exceptionDetails || {};
      const desc = det.exception?.description || det.text || "Uncaught exception";
      this.pageErrors.push({
        text: desc,
        line: det.lineNumber,
        col: det.columnNumber,
      });
    } else if (method === "Network.responseReceived") {
      const status = params.response?.status || 0;
      const url = params.response?.url || "";
      if (status >= 500) {
        this.http500s.push({ status, url });
      }
    } else if (method === "Network.loadingFailed") {
      const errText = params.errorText || "";
      if (!params.canceled && errText !== "net::ERR_ABORTED") {
        this.failedRequests.push({
          requestId: params.requestId,
          errorText: errText,
          type: params.type,
        });
      }
    }
  }

  async send(method, params = {}, timeoutMs = 10000) {
    if (this._closed) throw new Error("CdpPage is already closed");
    return this.browser._send(method, params, this.sessionId, timeoutMs);
  }

  clearErrors() {
    this.consoleErrors.length = 0;
    this.pageErrors.length = 0;
    this.http500s.length = 0;
    this.failedRequests.length = 0;
  }

  getErrors() {
    return {
      consoleErrors: [...this.consoleErrors],
      pageErrors: [...this.pageErrors],
      http500s: [...this.http500s],
      failedRequests: [...this.failedRequests],
    };
  }

  assertZeroErrors(label = "page") {
    const { consoleErrors, pageErrors, http500s, failedRequests } = this.getErrors();
    const parts = [];
    if (consoleErrors.length) parts.push(`consoleErrors=${JSON.stringify(consoleErrors)}`);
    if (pageErrors.length) parts.push(`pageErrors=${JSON.stringify(pageErrors)}`);
    if (http500s.length) parts.push(`http500s=${JSON.stringify(http500s)}`);
    if (failedRequests.length) parts.push(`failedRequests=${JSON.stringify(failedRequests)}`);
    if (parts.length > 0) {
      throw new Error(`Runtime errors on ${label}: ${parts.join("; ")}`);
    }
  }

  async setViewport({ width, height, deviceScaleFactor = 2, mobile = false }) {
    await this.send("Emulation.setDeviceMetricsOverride", {
      width,
      height,
      deviceScaleFactor,
      mobile,
    });
  }

  async setColorScheme(scheme) {
    await this.send("Emulation.setEmulatedMedia", {
      features: [{ name: "prefers-color-scheme", value: scheme }],
    });
  }

  async goto(url, { waitForSelector = null, readyExpr = null, timeoutMs = 8000 } = {}) {
    let loadFired = false;
    let loadResolve = null;
    const loadPromise = new Promise((resolve) => {
      loadResolve = resolve;
    });
    const unsub = this.browser._subscribeSession(this.sessionId, (method) => {
      if (method === "Page.loadEventFired" && !loadFired) {
        loadFired = true;
        loadResolve();
      }
    });

    try {
      const navRes = await this.send("Page.navigate", { url });
      if (navRes?.errorText) {
        throw new Error(`Page.navigate failed for ${url}: ${navRes.errorText}`);
      }
      await Promise.race([
        loadPromise,
        new Promise((_, reject) =>
          setTimeout(() => reject(new Error(`Timed out waiting for loadEventFired: ${url}`)), timeoutMs),
        ),
      ]);
    } finally {
      unsub();
    }

    if (waitForSelector) {
      await this.waitFor(
        `Boolean(document.querySelector(${JSON.stringify(waitForSelector)}))`,
        { timeoutMs, label: `selector ${waitForSelector}` },
      );
    }
    if (readyExpr) {
      await this.waitFor(readyExpr, { timeoutMs, label: `readyExpr (${readyExpr})` });
    }
  }

  async evaluate(expr, { awaitPromise = true, timeoutMs = 6000 } = {}) {
    const res = await this.send(
      "Runtime.evaluate",
      {
        expression: expr,
        returnByValue: true,
        awaitPromise,
      },
      timeoutMs,
    );
    if (res?.exceptionDetails) {
      const det = res.exceptionDetails;
      const msg = det.exception?.description || det.text || "Runtime.evaluate exception";
      throw new Error(`Evaluate failed: ${msg}`);
    }
    return res?.result?.value;
  }

  async waitFor(predicateExpr, { timeoutMs = 6000, intervalMs = 40, label = "predicate" } = {}) {
    const deadline = Date.now() + timeoutMs;
    let lastErr = null;
    while (Date.now() < deadline) {
      try {
        const val = await this.evaluate(`Boolean(${predicateExpr})`);
        if (val) return true;
      } catch (err) {
        lastErr = err;
      }
      await new Promise((r) => setTimeout(r, intervalMs));
    }
    const extra = lastErr ? ` (last error: ${lastErr.message})` : "";
    throw new Error(`Timed out after ${timeoutMs}ms waiting for ${label}${extra}`);
  }

  async click(selector) {
    const box = await this.evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return { error: "not_found" };
      if (el.disabled) return { error: "disabled" };
      let target = el;
      let st = getComputedStyle(target);
      if (st.display === "none" || st.visibility === "hidden") return { error: "hidden" };
      let r = target.getBoundingClientRect();
      if ((r.width <= 0 || r.height <= 0) && el.tagName === "INPUT" && el.closest("label")) {
        target = el.closest("label");
        st = getComputedStyle(target);
        if (st.display === "none" || st.visibility === "hidden") return { error: "hidden" };
        r = target.getBoundingClientRect();
      }
      target.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      r = target.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return { error: "zero_rect" };
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    })()`);
    if (box?.error) {
      throw new Error(`Cannot click ${selector}: ${box.error}`);
    }
    await this.clickAt(box.x, box.y);
  }

  async clickByText(containerSelector, itemSelector, textSubstring) {
    const box = await this.evaluate(`(() => {
      const root = document.querySelector(${JSON.stringify(containerSelector)});
      if (!root) return { error: "container_not_found" };
      const items = [...root.querySelectorAll(${JSON.stringify(itemSelector)})];
      const target = items.find(el => (el.textContent || "").includes(${JSON.stringify(textSubstring)}));
      if (!target) return { error: "item_not_found" };
      if (target.disabled) return { error: "disabled" };
      const st = getComputedStyle(target);
      if (st.display === "none" || st.visibility === "hidden") return { error: "hidden" };
      target.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      const r = target.getBoundingClientRect();
      if (r.width <= 0 || r.height <= 0) return { error: "zero_rect" };
      return { x: r.left + r.width / 2, y: r.top + r.height / 2 };
    })()`);
    if (box?.error) {
      throw new Error(
        `Cannot clickByText(${containerSelector}, ${itemSelector}, ${textSubstring}): ${box.error}`,
      );
    }
    await this.clickAt(box.x, box.y);
  }

  async clickAt(x, y) {
    await this.send("Input.dispatchMouseEvent", {
      type: "mouseMoved",
      x,
      y,
      button: "none",
      clickCount: 0,
    });
    await this.send("Input.dispatchMouseEvent", {
      type: "mousePressed",
      x,
      y,
      button: "left",
      clickCount: 1,
    });
    await this.send("Input.dispatchMouseEvent", {
      type: "mouseReleased",
      x,
      y,
      button: "left",
      clickCount: 1,
    });
  }

  async pressKey(keyName, { shift = false } = {}) {
    const def = KEY_DEFS[keyName] || {
      key: keyName,
      code: keyName,
      keyCode: keyName.length === 1 ? keyName.toUpperCase().charCodeAt(0) : 0,
    };
    const modifiers = shift ? 8 : 0;
    const base = {
      key: def.key,
      code: def.code,
      windowsVirtualKeyCode: def.keyCode,
      nativeVirtualKeyCode: def.keyCode,
      modifiers,
    };
    await this.send("Input.dispatchKeyEvent", {
      type: "rawKeyDown",
      ...base,
    });
    if (keyName === "Enter" || keyName === "Space") {
      await this.send("Input.dispatchKeyEvent", {
        type: "char",
        text: keyName === "Enter" ? "\r" : " ",
        unmodifiedText: keyName === "Enter" ? "\r" : " ",
        ...base,
      });
    }
    await this.send("Input.dispatchKeyEvent", {
      type: "keyUp",
      ...base,
    });
  }

  async setRangeValue(selector, value, { commit = true } = {}) {
    const ok = await this.evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      setter.call(el, String(${JSON.stringify(value)}));
      el.dispatchEvent(new Event("input", { bubbles: true }));
      if (${commit ? "true" : "false"}) {
        el.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return true;
    })()`);
    if (!ok) throw new Error(`Range slider not found: ${selector}`);
  }

  async dragRangeToRatio(selector, ratio, { steps = 5 } = {}) {
    const clamped = Math.max(0.02, Math.min(0.98, ratio));
      const rect = await this.evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return null;
      el.scrollIntoView({ block: "center", inline: "center", behavior: "instant" });
      const r = el.getBoundingClientRect();
      return { left: r.left, top: r.top, width: r.width, height: r.height };
    })()`);
    if (!rect || rect.width <= 0 || rect.height <= 0) {
      throw new Error(`Cannot drag range slider ${selector}: missing or zero rect`);
    }
    const startX = rect.left + rect.width * 0.5;
    const targetX = rect.left + rect.width * clamped;
    const y = rect.top + rect.height / 2;

    await this.send("Input.dispatchMouseEvent", {
      type: "mouseMoved",
      x: startX,
      y,
      button: "none",
      clickCount: 0,
    });
    await this.send("Input.dispatchMouseEvent", {
      type: "mousePressed",
      x: startX,
      y,
      button: "left",
      clickCount: 1,
    });
    for (let i = 1; i <= steps; i++) {
      const x = startX + ((targetX - startX) * i) / steps;
      await this.send("Input.dispatchMouseEvent", {
        type: "mouseMoved",
        x,
        y,
        button: "left",
        buttons: 1,
        clickCount: 0,
      });
    }
    await this.send("Input.dispatchMouseEvent", {
      type: "mouseReleased",
      x: targetX,
      y,
      button: "left",
      clickCount: 1,
    });
  }

  async setInputValue(
    selector,
    value,
    { triggerInput = true, triggerChange = true, pressEnter = false } = {},
  ) {
    const ok = await this.evaluate(`(() => {
      const el = document.querySelector(${JSON.stringify(selector)});
      if (!el) return false;
      el.focus();
      const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set;
      setter.call(el, String(${JSON.stringify(value)}));
      if (${triggerInput ? "true" : "false"}) {
        el.dispatchEvent(new Event("input", { bubbles: true }));
      }
      if (${triggerChange ? "true" : "false"}) {
        el.dispatchEvent(new Event("change", { bubbles: true }));
      }
      return true;
    })()`);
    if (!ok) throw new Error(`Input element not found: ${selector}`);
    if (pressEnter) {
      await this.pressKey("Enter");
    }
  }

  async measureLayout(selectors = []) {
    return this.evaluate(`(() => {
      const docEl = document.documentElement;
      const body = document.body;
      const rects = {};
      for (const sel of ${JSON.stringify(selectors)}) {
        const el = document.querySelector(sel);
        if (!el) {
          rects[sel] = null;
        } else {
          const r = el.getBoundingClientRect();
          const st = getComputedStyle(el);
          rects[sel] = {
            left: r.left,
            top: r.top,
            right: r.right,
            bottom: r.bottom,
            width: r.width,
            height: r.height,
            scrollWidth: el.scrollWidth,
            clientWidth: el.clientWidth,
            display: st.display,
            visibility: st.visibility,
            hidden: !!el.hidden,
          };
        }
      }
      return {
        innerWidth: window.innerWidth,
        innerHeight: window.innerHeight,
        scrollWidth: docEl.scrollWidth,
        clientWidth: docEl.clientWidth,
        scrollHeight: docEl.scrollHeight,
        clientHeight: docEl.clientHeight,
        bodyScrollWidth: body ? body.scrollWidth : 0,
        bodyClientWidth: body ? body.clientWidth : 0,
        rects,
      };
    })()`);
  }

  async close() {
    if (this._closed) return;
    this._closed = true;
    this._unsubscribe();
    try {
      await this.browser._send("Target.closeTarget", { targetId: this.targetId });
    } catch {
      // ignore
    }
    if (this.browserContextId) {
      try {
        await this.browser._send("Target.disposeBrowserContext", {
          browserContextId: this.browserContextId,
        });
      } catch {
        // ignore
      }
    }
  }
}

export class CdpBrowser {
  constructor({ child, ws, userDataDir }) {
    this.child = child;
    this.ws = ws;
    this.userDataDir = userDataDir;
    this._nextId = 1;
    this._pending = new Map();
    this._sessionListeners = new Map();
    this._closingPromise = null;
    this._closed = false;

    this.ws.addEventListener("message", (ev) => {
      let msg;
      try {
        msg = JSON.parse(typeof ev.data === "string" ? ev.data : String(ev.data));
      } catch {
        return;
      }
      if (msg.id !== undefined) {
        const entry = this._pending.get(msg.id);
        if (entry) {
          this._pending.delete(msg.id);
          clearTimeout(entry.timer);
          if (msg.error) {
            entry.reject(new Error(`CDP error (${entry.method}): ${msg.error.message}`));
          } else {
            entry.resolve(msg.result);
          }
        }
      } else if (msg.method) {
        const sid = msg.sessionId || "__browser__";
        const listeners = this._sessionListeners.get(sid);
        if (listeners) {
          for (const fn of [...listeners]) {
            try {
              fn(msg.method, msg.params || {});
            } catch {
              // ignore listener errors
            }
          }
        }
      }
    });

    this.ws.addEventListener("close", () => {
      for (const [id, entry] of this._pending) {
        clearTimeout(entry.timer);
        entry.reject(new Error(`CDP WebSocket closed while waiting for ${entry.method}`));
        this._pending.delete(id);
      }
    });
  }

  static async launch({ timeoutMs = 12000 } = {}) {
    registerBrowserCleanup();
    const bin = resolveChromeBinary();
    if (!bin) {
      throw new Error(
        "Headless Chromium not found; set LUMI_CHROME_BIN or install Playwright Chromium.",
      );
    }

    const userDataDir = fs.mkdtempSync(path.join(os.tmpdir(), "lumi-e2e-chrome-"));
    const args = [
      "--headless",
      "--disable-gpu",
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-background-timer-throttling",
      "--disable-renderer-backgrounding",
      "--remote-debugging-port=0",
      `--user-data-dir=${userDataDir}`,
      "about:blank",
    ];

    const child = spawn(bin, args, {
      stdio: ["ignore", "pipe", "pipe"],
    });

    let capturedOut = "";
    const wsUrl = await new Promise((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        try {
          child.kill("SIGKILL");
        } catch {
          // ignore
        }
        fs.rmSync(userDataDir, { recursive: true, force: true });
        reject(new Error(`Chromium CDP did not start within ${timeoutMs}ms. Output=${capturedOut}`));
      }, timeoutMs);

      const onChunk = (chunk) => {
        capturedOut += chunk;
        const m = capturedOut.match(/DevTools listening on (ws:\/\/[^\s]+)/);
        if (m && !settled) {
          settled = true;
          clearTimeout(timer);
          resolve(m[1]);
        }
      };

      child.stderr.setEncoding("utf8");
      child.stderr.on("data", onChunk);
      child.stdout.setEncoding("utf8");
      child.stdout.on("data", onChunk);
      child.once("error", (err) => {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          fs.rmSync(userDataDir, { recursive: true, force: true });
          reject(new Error(`Failed to spawn Chromium: ${err.message}`));
        }
      });
      child.once("exit", (code, sig) => {
        if (!settled) {
          settled = true;
          clearTimeout(timer);
          fs.rmSync(userDataDir, { recursive: true, force: true });
          reject(
            new Error(
              `Chromium exited before DevTools ready (code=${code}, sig=${sig}). Output=${capturedOut}`,
            ),
          );
        }
      });
    });

    const ws = new WebSocket(wsUrl);
    try {
      await new Promise((resolve, reject) => {
        const onOpen = () => {
          ws.removeEventListener("error", onErr);
          resolve();
        };
        const onErr = (err) => {
          ws.removeEventListener("open", onOpen);
          reject(new Error(`Failed to connect CDP WebSocket: ${err?.message || "error"}`));
        };
        ws.addEventListener("open", onOpen, { once: true });
        ws.addEventListener("error", onErr, { once: true });
      });
    } catch (err) {
      try {
        ws.close();
      } catch {
        // ignore
      }
      try {
        if (child.exitCode === null && child.signalCode === null) {
          child.kill("SIGKILL");
        }
      } catch {
        // ignore
      }
      try {
        fs.rmSync(userDataDir, { recursive: true, force: true });
      } catch {
        // ignore
      }
      throw err;
    }

    const browser = new CdpBrowser({ child, ws, userDataDir });
    activeBrowsers.add(browser);
    return browser;
  }

  _subscribeSession(sessionId, fn) {
    let set = this._sessionListeners.get(sessionId);
    if (!set) {
      set = new Set();
      this._sessionListeners.set(sessionId, set);
    }
    set.add(fn);
    return () => {
      set.delete(fn);
      if (set.size === 0) this._sessionListeners.delete(sessionId);
    };
  }

  _send(method, params = {}, sessionId = null, timeoutMs = 10000) {
    if (this._closed || this.ws.readyState !== WebSocket.OPEN) {
      return Promise.reject(new Error(`Cannot send ${method}: CDP connection is closed`));
    }
    const id = this._nextId++;
    const payload = { id, method, params };
    if (sessionId) payload.sessionId = sessionId;

    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this._pending.delete(id);
        reject(new Error(`CDP command timed out after ${timeoutMs}ms: ${method}`));
      }, timeoutMs);
      this._pending.set(id, { resolve, reject, timer, method });
      this.ws.send(JSON.stringify(payload));
    });
  }

  async newPage({
    width = 956,
    height = 784,
    deviceScaleFactor = 2,
    colorScheme = "light",
    isolated = true,
  } = {}) {
    let browserContextId = null;
    if (isolated) {
      const ctx = await this._send("Target.createBrowserContext", {
        disposeOnDetach: true,
      });
      browserContextId = ctx.browserContextId;
    }
    const targetParams = { url: "about:blank" };
    if (browserContextId) targetParams.browserContextId = browserContextId;
    const { targetId } = await this._send("Target.createTarget", targetParams);
    const { sessionId } = await this._send("Target.attachToTarget", {
      targetId,
      flatten: true,
    });

    const page = new CdpPage(this, { targetId, sessionId, browserContextId });
    await page.send("Page.enable");
    await page.send("Runtime.enable");
    await page.send("Network.enable");
    await page.send("DOM.enable");
    await page.setViewport({ width, height, deviceScaleFactor });
    await page.setColorScheme(colorScheme);
    return page;
  }

  _forceSyncCleanup() {
    try {
      if (this.child.exitCode === null && this.child.signalCode === null) {
        this.child.kill("SIGKILL");
      }
    } catch {
      // ignore
    }
    try {
      fs.rmSync(this.userDataDir, { recursive: true, force: true });
    } catch {
      // ignore
    }
  }

  async close() {
    if (this._closingPromise) return this._closingPromise;
    this._closingPromise = (async () => {
      if (this._closed) return;
      this._closed = true;
      try {
        if (this.ws.readyState === WebSocket.OPEN) {
          await Promise.race([
            this._send("Browser.close"),
            new Promise((r) => setTimeout(r, 500)),
          ]).catch(() => {});
          this.ws.close();
        }
      } catch {
        // ignore
      }

      if (this.child.exitCode === null && this.child.signalCode === null) {
        try {
          this.child.kill("SIGTERM");
        } catch {
          // ignore
        }
        await new Promise((resolve) => {
          const timer = setTimeout(() => {
            try {
              if (this.child.exitCode === null) this.child.kill("SIGKILL");
            } catch {
              // ignore
            }
            resolve();
          }, 1500);
          this.child.once("exit", () => {
            clearTimeout(timer);
            resolve();
          });
        });
      }

      try {
        fs.rmSync(this.userDataDir, { recursive: true, force: true });
      } catch {
        // ignore
      }
      activeBrowsers.delete(this);
    })();
    return this._closingPromise;
  }
}
