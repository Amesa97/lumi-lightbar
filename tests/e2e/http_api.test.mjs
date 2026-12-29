import { describe, it, before, after, beforeEach } from "node:test";
import assert from "node:assert/strict";
import http from "node:http";
import net from "node:net";
import { MockUIServer } from "./server_harness.mjs";

function rawHttpRequest(baseUrl, { method = "GET", path = "/", headers = {}, body = "" } = {}) {
  const url = new URL(path, baseUrl);
  const reqHeaders = { Connection: "close", ...headers };
  if (body && !("Content-Length" in reqHeaders) && !("content-length" in reqHeaders)) {
    reqHeaders["Content-Length"] = String(Buffer.byteLength(body));
  }
  return new Promise((resolve, reject) => {
    const req = http.request(
      url,
      { method, headers: reqHeaders, agent: false },
      (res) => {
        const chunks = [];
        res.on("data", (c) => chunks.push(c));
        res.on("end", () => {
          resolve({
            status: res.statusCode,
            headers: res.headers,
            text: Buffer.concat(chunks).toString("utf8"),
          });
        });
      },
    );
    req.on("error", reject);
    if (body) req.write(body);
    req.end();
  });
}

describe("REQ-8: DashboardHTTPServer HTTP API, Auth & Validation (T1-39..44, T2-36..45)", () => {
  let server;

  before(async () => {
    server = await MockUIServer.start({ preset: "default" });
  });

  after(async () => {
    if (server) await server.close();
  });

  beforeEach(async () => {
    await server.testReset("default");
  });

  it("T1-39: GET / and /popover?embed=1 return 200 HTML with injected token and security headers", async () => {
    for (const p of [`/?token=${server.token}`, `/index.html?token=${server.token}`, `/popover?embed=1&token=${server.token}`, `/popover.html?token=${server.token}`]) {
      const resp = await server.rawFetch(p);
      assert.equal(resp.status, 200, `Expected 200 for ${p}`);
      assert.match(resp.headers.get("content-type") || "", /^text\/html/);
      assert.equal(resp.headers.get("cache-control"), "no-store");
      assert.equal(resp.headers.get("referrer-policy"), "no-referrer");
      assert.equal(resp.headers.get("x-content-type-options"), "nosniff");
      const html = await resp.text();
      assert.ok(
        html.includes(`window.__LIGHTBAR_TOKEN__ = "${server.token}"`),
        `${p} missing injected __LIGHTBAR_TOKEN__`,
      );
      assert.ok(html.includes(`?token=${server.token}`), `${p} missing injected query token`);
      assert.ok(!html.includes("__LIGHTBAR_TOKEN_SCRIPT__"));
      assert.ok(!html.includes("__LIGHTBAR_QUERY_TOKEN__"));
    }
  });

  it("T1-40: all whitelisted static assets return 200 with expected content types", async () => {
    const assets = [
      ["/styles.css", /^text\/css/],
      ["/popover.css", /^text\/css/],
      ["/client.js", /^application\/javascript/],
      ["/app.js", /^application\/javascript/],
      ["/i18n.js", /^application\/javascript/],
      ["/popover.js", /^application\/javascript/],
      ["/app_icon.png", /^image\/png/],
    ];
    for (const [assetPath, ctRe] of assets) {
      const resp = await server.rawFetch(`${assetPath}?token=${server.token}`);
      assert.equal(resp.status, 200, `Expected 200 for ${assetPath}`);
      assert.match(resp.headers.get("content-type") || "", ctRe);
      const buf = Buffer.from(await resp.arrayBuffer());
      assert.ok(buf.byteLength > 0, `Empty asset ${assetPath}`);
    }
  });

  it("T1-41: GET /api/state with X-LightBar-Token returns full Lumi v2.0 state schema", async () => {
    const { status, data } = await server.apiGet("/api/state");
    assert.equal(status, 200);
    assert.equal(data.ok, true);
    assert.equal(data.version, "2.1.0");
    for (const key of [
      "app_name",
      "version",
      "language",
      "resolved_language",
      "ui_theme",
      "open_at_login",
      "auto_update_enabled",
      "als_gate_lux",
      "bright_lux_threshold",
      "did",
      "light_groups",
      "focus",
      "break_reminder",
      "rhythm",
      "ble",
      "update",
    ]) {
      assert.ok(key in data, `/api/state missing key: ${key}`);
    }
    assert.equal(data.update.state, "idle");
    assert.equal(data.update.current_version, "2.1.0");
    assert.equal(data.update.can_install, false);
    assert.ok(Array.isArray(data.rhythm.curve) && data.rhythm.curve.length >= 13);
  });

  it("T1-42: POST /api/power, brightness, color_temp, mode, config, action mutate state cleanly", async () => {
    const pwr = await server.apiPost("/api/power", { power_on: false });
    assert.equal(pwr.status, 200);
    assert.equal(pwr.data.ok, true);
    assert.equal(pwr.data.power_on, false);

    await server.apiPost("/api/power", { power_on: true });

    const br = await server.apiPost("/api/brightness", { brightness: 42 });
    assert.equal(br.data.ok, true);
    assert.equal(br.data.brightness, 42);

    const ct = await server.apiPost("/api/color_temp", { color_temp: 3400 });
    assert.equal(ct.data.ok, true);
    assert.equal(ct.data.color_temp, 3400);

    const md = await server.apiPost("/api/mode", { mode: 2 });
    assert.equal(md.data.ok, true);
    assert.equal(md.data.mode, 2);

    const cfg = await server.apiPost("/api/config", { auto_enabled: false, language: "en" });
    assert.equal(cfg.data.ok, true);

    const act = await server.apiPost("/api/action", { action: "apply_scene", scene: "work" });
    assert.equal(act.data.ok, true);
    assert.equal(act.data.brightness, 80);
    assert.equal(act.data.color_temp, 5000);

    const st = await server.apiGet("/api/state");
    assert.equal(st.data.last_known_brightness, 80);
    assert.equal(st.data.last_known_color_temp, 5000);
    assert.equal(st.data.last_known_mode, 2);
    assert.equal(st.data.auto_enabled, false);
    assert.equal(st.data.resolved_language, "en");
  });

  it("T1-43: POST /api/group_power and /api/display_brightness mutate state and persist on GET /api/state", async () => {
    const disp = await server.apiPost("/api/display_brightness", { brightness: 33 });
    assert.equal(disp.status, 200);
    assert.equal(disp.data.ok, true);
    assert.equal(disp.data.brightness, 33);

    const grp = await server.apiPost("/api/group_power", { power_on: false, group_id: "grp_desk" });
    assert.equal(grp.status, 200);
    assert.equal(grp.data.ok, true);
    assert.equal(grp.data.power_on, false);

    const st = await server.apiGet("/api/state");
    assert.equal(st.data.last_display_brightness, 33);
    assert.equal(st.data.manual_display_brightness_override, true);
    assert.equal(st.data.last_group_power, false);

    // Also verify legacy grp_default fallback
    await server.testReset("legacy_group");
    const leg = await server.apiPost("/api/group_power", { power_on: true, group_id: "grp_default" });
    assert.equal(leg.data.ok, true);
    assert.equal(leg.data.group_id, "grp_default");
  });

  it("T1-44: POST /api/config auto_update_enabled and /api/action update_check/download/install follow UpdateManager contract", async () => {
    // 1. Check with no newer release -> up_to_date
    const upToDate = await server.apiPost("/api/action", { action: "update_check" });
    assert.equal(upToDate.data.ok, true);
    assert.equal(upToDate.data.update.state, "up_to_date");
    assert.equal(upToDate.data.update.can_install, false);

    // 2. Install before ready -> rejected
    const earlyInstall = await server.apiPost("/api/action", { action: "update_install" });
    assert.equal(earlyInstall.data.ok, false);
    assert.equal(earlyInstall.data.error_code, "not_ready");

    // 3. Disable auto_update_enabled, configure 2.2.0 -> check stops at 'available', download moves to 'ready', install moves to 'installing'
    const cfg = await server.apiPost("/api/config", { auto_update_enabled: false });
    assert.equal(cfg.data.ok, true);
    assert.equal(cfg.data.state.auto_update_enabled, false);

    await server.testSetState({
      mock_latest_release: {
        version: "2.2.0",
        release_notes: "- Dual-module split UI\n- Signed background update",
        can_install: true,
      },
    });
    const avail = await server.apiPost("/api/action", { action: "update_check" });
    assert.equal(avail.data.ok, true);
    assert.equal(avail.data.update.state, "available");
    assert.equal(avail.data.update.latest_version, "2.2.0");
    assert.equal(avail.data.update.can_install, false);

    const ready = await server.apiPost("/api/action", { action: "update_download" });
    assert.equal(ready.data.ok, true);
    assert.equal(ready.data.update.state, "ready");
    assert.equal(ready.data.update.progress, 1.0);
    assert.equal(ready.data.update.can_install, true);

    const inst = await server.apiPost("/api/action", { action: "update_install" });
    assert.equal(inst.data.ok, true);
    assert.equal(inst.data.update.state, "installing");
  });

  it("T2-36: missing, wrong, or non-ASCII token returns 403 forbidden across HTML, assets, and API", async () => {
    const checks = [
      ["GET", "/"],
      ["GET", "/popover"],
      ["GET", "/styles.css"],
      ["GET", "/api/state"],
      ["POST", "/api/power"],
    ];
    for (const [method, p] of checks) {
      const noTok = await rawHttpRequest(server.baseUrl, {
        method,
        path: p,
        headers: method === "POST" ? { "Content-Type": "application/json" } : {},
        body: method === "POST" ? "{}" : "",
      });
      assert.equal(noTok.status, 403, `Expected 403 without token on ${method} ${p}`);
      assert.deepEqual(JSON.parse(noTok.text), { ok: false, error: "forbidden" });

      const badTok = await rawHttpRequest(server.baseUrl, {
        method,
        path: `${p}?token=wrongtoken`,
        headers: {
          "X-LightBar-Token": "wrongtoken",
          ...(method === "POST" ? { "Content-Type": "application/json" } : {}),
        },
        body: method === "POST" ? "{}" : "",
      });
      assert.equal(badTok.status, 403, `Expected 403 with wrong token on ${method} ${p}`);
    }

    // Non-ASCII token rejected via raw HTTP header
    const nonAscii = await rawHttpRequest(server.baseUrl, {
      method: "GET",
      path: "/?token=%E4%B8%AD%E6%96%87",
    });
    assert.equal(nonAscii.status, 403);
  });

  it("T2-37: token passed ONLY in URL query on /api/* without X-Lightbar-Token returns 403", async () => {
    const getApi = await rawHttpRequest(server.baseUrl, {
      method: "GET",
      path: `/api/state?token=${server.token}`,
    });
    assert.equal(getApi.status, 403);

    const postApi = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: `/api/power?token=${server.token}`,
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ power_on: true }),
    });
    assert.equal(postApi.status, 403);
  });

  it("T2-38: POST /api/config with non-JSON Content-Type returns 415", async () => {
    const resp = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/api/config",
      headers: {
        "Content-Type": "text/plain",
        "X-LightBar-Token": server.token,
      },
      body: '{"auto_enabled":false}',
    });
    assert.equal(resp.status, 415);
    const data = JSON.parse(resp.text);
    assert.equal(data.ok, false);
    assert.equal(data.error, "expected application/json");
  });

  it("T2-39: malformed JSON, non-object JSON, invalid Content-Length, and >64KB payload return 400", async () => {
    const badJson = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/api/config",
      headers: {
        "Content-Type": "application/json",
        "X-LightBar-Token": server.token,
      },
      body: "{bad_json",
    });
    assert.equal(badJson.status, 400);
    assert.equal(JSON.parse(badJson.text).error, "invalid json");

    const arrJson = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/api/config",
      headers: {
        "Content-Type": "application/json",
        "X-LightBar-Token": server.token,
      },
      body: "[1, 2, 3]",
    });
    assert.equal(arrJson.status, 400);
    assert.equal(JSON.parse(arrJson.text).error, "invalid json");

    const badLen = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/api/config",
      headers: {
        "Content-Type": "application/json",
        "X-LightBar-Token": server.token,
        "Content-Length": "not-a-number",
      },
    });
    assert.equal(badLen.status, 400);

    const tooBigBody = JSON.stringify({ device_name: "x".repeat(70000) });
    const tooBig = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/api/config",
      headers: {
        "Content-Type": "application/json",
        "X-LightBar-Token": server.token,
      },
      body: tooBigBody,
    });
    assert.equal(tooBig.status, 400);
    assert.equal(JSON.parse(tooBig.text).error, "payload too large");
  });

  it("T2-40: path traversal, unknown static assets, and unknown routes return 404", async () => {
    const traversal = await rawHttpRequest(server.baseUrl, {
      method: "GET",
      path: `/../../etc/passwd?token=${server.token}`,
    });
    assert.equal(traversal.status, 404);

    const srcProbe = await rawHttpRequest(server.baseUrl, {
      method: "GET",
      path: `/ui_server.py?token=${server.token}`,
    });
    assert.equal(srcProbe.status, 404);

    const unknownApi = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/api/unknown_route",
      headers: {
        "Content-Type": "application/json",
        "X-LightBar-Token": server.token,
      },
      body: "{}",
    });
    assert.equal(unknownApi.status, 404);
    assert.equal(JSON.parse(unknownApi.text).error, "unknown route");

    const nonApiPost = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/index.html",
      headers: {
        "Content-Type": "application/json",
        "X-LightBar-Token": server.token,
      },
      body: "{}",
    });
    assert.equal(nonApiPost.status, 404);
  });

  it("T2-41: config validation rejects mistyped booleans, non-integer floats, out-of-bounds, bad HH:MM, and crossed RSSI", async () => {
    const invalidPayloads = [
      { auto_enabled: "true" },
      { focus_default_minutes: 25.5 },
      { focus_default_minutes: 4 },
      { focus_default_minutes: 241 },
      { rhythm_morning_start: "25:99" },
      { ble_lock_rssi: -50, ble_unlock_rssi: -60 },
      { ble_lock_rssi: -50 }, // crosses default ble_unlock_rssi=-60
      { ui_theme: "neon" },
    ];
    for (const payload of invalidPayloads) {
      const { status, data } = await server.apiPost("/api/config", payload);
      assert.equal(status, 200);
      assert.equal(data.ok, false, `Expected validation rejection for ${JSON.stringify(payload)}`);
      assert.ok(typeof data.error === "string" && data.error.length > 0);
    }
  });

  it("T2-42: exception in state_provider or action_callback returns 500 JSON without crashing server", async () => {
    await server.testSetState({ raise_next_request: true });
    const errGet = await server.apiGet("/api/state");
    assert.equal(errGet.status, 500);
    assert.equal(errGet.data.ok, false);
    assert.match(errGet.data.error, /Simulated state provider failure/);

    await server.testSetState({ raise_next_request: true });
    const errPost = await server.apiPost("/api/action", { action: "sync_state" });
    assert.equal(errPost.status, 500);
    assert.equal(errPost.data.ok, false);
    assert.match(errPost.data.error, /Simulated action callback failure/);

    // Server remains healthy afterward
    const okAfter = await server.apiGet("/api/state");
    assert.equal(okAfter.status, 200);
    assert.equal(okAfter.data.ok, true);
  });

  it("T2-43: 30 concurrent mixed GET /api/state and POST /api/config requests succeed with 0 ECONNRESET and 0 HTTP 500s", async () => {
    const requests = Array.from({ length: 30 }, (_, idx) => {
      if (idx % 2 === 0) {
        return server.apiGet("/api/state");
      }
      return server.apiPost("/api/config", { bright_lux_threshold: 100 + idx });
    });

    const results = await Promise.all(requests);
    assert.equal(results.length, 30);
    for (let i = 0; i < results.length; i++) {
      const res = results[i];
      assert.equal(res.status, 200, `Request #${i} returned status ${res.status}`);
      assert.equal(res.data.ok, true, `Request #${i} failed: ${JSON.stringify(res.data)}`);
    }
  });

  it("T2-44: HTTP/1.1 keep-alive GET/POST errors, framing parity & boundary pipelining never desync", async () => {
    const port = Number(new URL(server.baseUrl).port);
    async function sendRawPipeline(rawPayload, { endWrite = false } = {}) {
      return new Promise((resolve, reject) => {
        const sock = net.createConnection({ host: "127.0.0.1", port }, () => {
          sock.write(rawPayload);
          if (endWrite) sock.end();
        });
        const chunks = [];
        sock.setTimeout(3000, () => {
          sock.destroy();
          reject(new Error("Socket timeout"));
        });
        sock.on("data", (c) => chunks.push(c));
        sock.on("end", () => resolve(Buffer.concat(chunks).toString("utf8")));
        sock.on("error", reject);
      });
    }

    const followGet = `GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nConnection: close\r\n\r\n`;
    const errorCases = [
      {
        status: 403,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: wrong\r\nContent-Type: application/json\r\nContent-Length: 21\r\n\r\n{"action":"sync_stat"}${followGet}`,
      },
      {
        status: 404,
        raw: `POST /api/unknown_route HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Length: 21\r\n\r\n{"action":"sync_stat"}${followGet}`,
      },
      {
        status: 415,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: text/plain\r\nContent-Length: 21\r\n\r\n{"action":"sync_stat"}${followGet}`,
      },
      {
        status: 415,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Type: text/plain\r\nContent-Length: 2\r\n\r\n{}${followGet}`,
      },
      {
        status: 400,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Length: 2\r\nContent-Length: 2\r\n\r\n{}${followGet}`,
      },
      {
        status: 400,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Length: 1_0\r\n\r\n{"a":1234}${followGet}`,
      },
      {
        status: 400,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n${followGet}`,
      },
      {
        status: 400,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nTransfer-Encoding: identity\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n${followGet}`,
      },
      {
        status: 400,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nTransfer-Encoding: identity, chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n${followGet}`,
      },
      {
        status: 400,
        raw: `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Length: ${"1" + "0".repeat(5000)}\r\n\r\n{}${followGet}`,
      },
      {
        status: 400,
        raw: `GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nTransfer-Encoding: chunked\r\n\r\n5\r\nhello\r\n0\r\n\r\n${followGet}`,
      },
      {
        status: 403,
        raw: `GET / HTTP/1.1\r\nHost: 127.0.0.1\r\nContent-Length: 10\r\n\r\n{"a":1234}${followGet}`,
      },
      {
        status: 404,
        raw: `GET /nonexistent HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Length: 10\r\n\r\n{"a":1234}${followGet}`,
      },
      {
        status: 400,
        raw: `GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Length: 10\r\n\r\n{"a":1234}${followGet}`,
      },
    ];
    for (const { status, raw } of errorCases) {
      const resp = await sendRawPipeline(raw);
      assert.equal(resp.startsWith(`HTTP/1.1 ${status} `), true, `Expected ${status}, got: ${resp}`);
      assert.match(resp, /Connection: close/i);
      assert.equal(resp.includes("200 OK"), false, `Unexpected 200 OK in pipelined error response: ${resp}`);
      assert.equal(resp.includes("Bad request syntax"), false, `Keep-alive desync detected: ${resp}`);
      assert.equal(resp.includes("Unsupported method"), false, `Keep-alive desync detected: ${resp}`);
    }

    // Truncated POST body returns 400 + Connection: close
    const truncResp = await sendRawPipeline(
      `POST /api/action HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Length: 20\r\n\r\nhello`,
      { endWrite: true },
    );
    assert.equal(truncResp.startsWith("HTTP/1.1 400 "), true, `Expected 400 for truncated body: ${truncResp}`);
    assert.match(truncResp, /Connection: close/i);

    // Positive GET & POST framing boundaries pipelined with GET /api/state -> two 200 OKs
    const exact64kBody = '{"pad":"' + "x".repeat(65536 - 10) + '"}';
    assert.equal(Buffer.byteLength(exact64kBody), 65536);
    const positiveCases = [
      `GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Length: 0\r\n\r\n${followGet}`,
      `GET /api/state HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nTransfer-Encoding: identity\r\n\r\n${followGet}`,
      `POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nTransfer-Encoding: identity\r\nContent-Length: 2\r\n\r\n{}${followGet}`,
      `POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Length: 0\r\n\r\n${followGet}`,
      `POST /api/config HTTP/1.1\r\nHost: 127.0.0.1\r\nX-LightBar-Token: ${server.token}\r\nContent-Type: application/json\r\nContent-Length: 65536\r\n\r\n${exact64kBody}${followGet}`,
    ];
    for (const raw of positiveCases) {
      const resp = await sendRawPipeline(raw);
      const okMatches = resp.match(/HTTP\/1\.1 200 OK/g) || [];
      assert.equal(okMatches.length, 2, `Expected 2 x 200 OK, got: ${resp.slice(0, 300)}`);
      assert.equal(resp.includes("Bad request syntax"), false);
    }
  });

  it("T2-45: Huge integer payloads (>= 10**309) in /api/config return clean localized JSON errors", async () => {
    const hugeJson = '{"break_interval_minutes":' + "1" + "0".repeat(400) + "}";
    const resp = await rawHttpRequest(server.baseUrl, {
      method: "POST",
      path: "/api/config",
      headers: {
        "Content-Type": "application/json",
        "X-LightBar-Token": server.token,
      },
      body: hugeJson,
    });
    assert.equal(resp.status, 200);
    const data = JSON.parse(resp.text);
    assert.equal(data.ok, false);
    assert.equal(data.error.includes("too large to convert"), false);
    assert.ok(data.error.length > 0);
  });
});
