import { spawn, execFileSync } from "node:child_process";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));
export const REPO_ROOT = path.resolve(__dirname, "../..");
const MOCK_SERVER_SCRIPT = path.join(__dirname, "mock_ui_server.py");

const activeChildren = new Set();
let cleanupRegistered = false;

function registerProcessCleanup() {
  if (cleanupRegistered) return;
  cleanupRegistered = true;
  const killAll = () => {
    for (const child of activeChildren) {
      try {
        if (!child.killed) child.kill("SIGTERM");
      } catch {
        // Ignore cleanup errors
      }
    }
  };
  process.once("exit", killAll);
  process.once("SIGINT", () => {
    killAll();
    process.exit(130);
  });
  process.once("SIGTERM", () => {
    killAll();
    process.exit(143);
  });
}

function isExecutableFile(p) {
  try {
    const st = fs.statSync(p);
    if (!(st.isFile() || st.isSymbolicLink())) return false;
    fs.accessSync(p, fs.constants.X_OK);
    return true;
  } catch {
    return false;
  }
}

export function resolvePythonBinary() {
  const envPy = process.env.LUMI_PYTHON_BIN;
  if (envPy) {
    if (!isExecutableFile(envPy)) {
      throw new Error(`LUMI_PYTHON_BIN is set but not found: ${envPy}`);
    }
    return envPy;
  }

  const candidates = [
    path.join(os.homedir(), ".local/share/lightbar-proximity/.venv/bin/python"),
    path.join(REPO_ROOT, ".venv/bin/python"),
  ];
  for (const c of candidates) {
    if (isExecutableFile(c)) return c;
  }

  for (const cmd of ["python3", "python"]) {
    try {
      const resolved = execFileSync("which", [cmd], { encoding: "utf8" }).trim();
      if (resolved && isExecutableFile(resolved)) return resolved;
    } catch {
      // Try next
    }
  }
  throw new Error(
    "No Python 3 interpreter found for mock_ui_server.py. Set LUMI_PYTHON_BIN.",
  );
}

export class MockUIServer {
  constructor({ child, info, pythonBin }) {
    this.child = child;
    this.url = info.url;
    this.popoverUrl = info.popover_url;
    this.baseUrl = info.base_url;
    this.port = info.port;
    this.token = info.token;
    this.pid = info.pid;
    this.pythonBin = pythonBin;
    this._closed = false;
    this._closingPromise = null;
  }

  static async start({ preset = "default", lang = null, theme = null, timeoutMs = 10000 } = {}) {
    registerProcessCleanup();
    const pythonBin = resolvePythonBinary();
    const args = [MOCK_SERVER_SCRIPT, "--preset", preset];
    if (lang) args.push("--lang", lang);
    if (theme) args.push("--theme", theme);

    const env = {
      ...process.env,
      PYTHONPATH: process.env.PYTHONPATH
        ? `${REPO_ROOT}${path.delimiter}${process.env.PYTHONPATH}`
        : REPO_ROOT,
      PYTHONUNBUFFERED: "1",
    };

    const child = spawn(pythonBin, args, {
      cwd: REPO_ROOT,
      env,
      stdio: ["pipe", "pipe", "pipe"],
    });
    activeChildren.add(child);

    let stderrBuf = "";
    let stdoutBuf = "";

    const info = await new Promise((resolve, reject) => {
      let settled = false;
      const timer = setTimeout(() => {
        if (settled) return;
        settled = true;
        try {
          child.kill("SIGKILL");
        } catch {
          // ignore
        }
        reject(
          new Error(
            `mock_ui_server.py did not print startup JSON within ${timeoutMs}ms. stderr=${stderrBuf}`,
          ),
        );
      }, timeoutMs);

      const fail = (err) => {
        if (settled) return;
        settled = true;
        clearTimeout(timer);
        try {
          if (child.exitCode === null && child.signalCode === null) {
            child.kill("SIGKILL");
          }
        } catch {
          // ignore
        }
        activeChildren.delete(child);
        reject(err);
      };

      child.stderr.setEncoding("utf8");
      child.stderr.on("data", (chunk) => {
        stderrBuf += chunk;
      });

      child.stdout.setEncoding("utf8");
      child.stdout.on("data", (chunk) => {
        stdoutBuf += chunk;
        const nlIdx = stdoutBuf.indexOf("\n");
        if (nlIdx === -1) return;
        const line = stdoutBuf.slice(0, nlIdx).trim();
        if (!line) return;
        try {
          const parsed = JSON.parse(line);
          if (!parsed.ok || !parsed.port || !parsed.token) {
            fail(new Error(`Unexpected mock_ui_server.py startup JSON: ${line}`));
            return;
          }
          settled = true;
          clearTimeout(timer);
          resolve(parsed);
        } catch (err) {
          fail(new Error(`Invalid startup JSON from mock_ui_server.py: ${line} (${err.message})`));
        }
      });

      child.once("error", (err) => {
        fail(new Error(`Failed to spawn mock_ui_server.py: ${err.message}`));
      });
      child.once("exit", (code, sig) => {
        activeChildren.delete(child);
        if (!settled) {
          fail(
            new Error(
              `mock_ui_server.py exited prematurely (code=${code}, signal=${sig}). stderr=${stderrBuf}`,
            ),
          );
        }
      });
    });

    child.once("exit", () => {
      activeChildren.delete(child);
    });

    return new MockUIServer({ child, info, pythonBin });
  }

  async rawFetch(reqPath, { method = "GET", headers = {}, body = undefined } = {}) {
    const targetUrl = `${this.baseUrl}${reqPath}`;
    return fetch(targetUrl, { method, headers, body });
  }

  async apiGet(reqPath = "/api/state", { token = this.token } = {}) {
    const headers = {};
    if (token !== null && token !== undefined) {
      headers["X-LightBar-Token"] = token;
    }
    const resp = await this.rawFetch(reqPath, { method: "GET", headers });
    const data = await resp.json();
    return { status: resp.status, headers: resp.headers, data };
  }

  async apiPost(reqPath, payload = {}, { token = this.token, contentType = "application/json" } = {}) {
    const headers = {};
    if (contentType) headers["Content-Type"] = contentType;
    if (token !== null && token !== undefined) {
      headers["X-LightBar-Token"] = token;
    }
    const body = typeof payload === "string" ? payload : JSON.stringify(payload);
    const resp = await this.rawFetch(reqPath, { method: "POST", headers, body });
    const data = await resp.json();
    return { status: resp.status, headers: resp.headers, data };
  }

  async testSetState(patch) {
    const { data } = await this.apiPost("/api/action", {
      action: "__test_set_state",
      patch,
    });
    if (!data.ok) throw new Error(`__test_set_state failed: ${data.error}`);
    return data.state;
  }

  async testReset(preset = null) {
    const payload = { action: "__test_reset" };
    if (preset) payload.preset = preset;
    const { data } = await this.apiPost("/api/action", payload);
    if (!data.ok) throw new Error(`__test_reset failed: ${data.error}`);
    return data.state;
  }

  async testGetLog() {
    const { data } = await this.apiPost("/api/action", { action: "__test_get_log" });
    if (!data.ok) throw new Error(`__test_get_log failed: ${data.error}`);
    return data.actions || [];
  }

  async testClearLog() {
    const { data } = await this.apiPost("/api/action", { action: "__test_clear_log" });
    if (!data.ok) throw new Error(`__test_clear_log failed: ${data.error}`);
    return true;
  }

  async close() {
    if (this._closingPromise) return this._closingPromise;
    this._closingPromise = (async () => {
      if (this._closed) return;
      this._closed = true;
      try {
        await Promise.race([
          this.apiPost("/api/action", { action: "__test_shutdown" }),
          new Promise((r) => setTimeout(r, 400)),
        ]);
      } catch {
        // Ignore if already stopped
      }
      try {
        this.child.stdin.end();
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
      activeChildren.delete(this.child);
    })();
    return this._closingPromise;
  }
}
