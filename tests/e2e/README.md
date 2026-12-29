# Lumi End-to-End (E2E) Browser & HTTP Test Suite

Requirement-driven, opaque-box E2E test suite for **Lumi** (`lumi-lightbar`) exercising the real `DashboardHTTPServer` (`lightbar_proximity/ui_server.py`) and real static frontend (`lightbar_proximity/ui/*`) inside headless Chromium over CDP 1.3 using Node 24 built-in `fetch`, `WebSocket`, and `node:test` (zero external npm dependencies).

## Structure

- `mock_ui_server.py` — Thread-safe, zero-disk/zero-network/zero-hardware mock daemon wrapping `DashboardHTTPServer`, reusing `AppConfig`, `validate_config_values`, `resolve_language`, `LumiRhythmEngine`, `updater.is_newer`, and `ambient` math. Named without `test_` prefix so `python -m unittest discover` does not collect it.
- `server_harness.mjs` — Python discovery, `mock_ui_server.py` subprocess lifecycle & cleanup, HTTP/test-control helpers (`__test_set_state`, `__test_reset`, `__test_shutdown`, `__test_get_log`).
- `cdp_client.mjs` — Zero-dependency Node 24 Chromium CDP driver (`CdpBrowser`, `CdpPage`), Chromium discovery (`LUMI_CHROME_BIN` -> Playwright cache -> system Chrome), runtime error collectors (`console.error`, `Runtime.exceptionThrown`, HTTP `>=500`, `Network.loadingFailed`), and cleanup guards.
- `helpers.mjs` — Target viewports (`POPOVER: 328x504`, `DESKTOP: 956x784`, `COMPACT: 760x620`), module-aware `gotoTab` & `dismissSplash`, adaptive `<details>` expansion (`ensureDetailsOpenFor`), two-solid-gradient-card Popover integrity (`assertPopoverIntegrity`), overflow/clipping/i18n/drag-strip invariants, and `INCLUDE_M1` gating.
- `http_api.test.mjs` — **16 tests** (`T1-39..44`, `T2-36..45`): pure HTTP auth, static asset whitelist, token injection, JSON/route validation, HTTP/1.1 keep-alive framing, `UpdateManager` action contract, concurrency stress, and error handling (runs even without Chromium).
- `tier1_features.test.mjs` — **38 tests** (`T1-01..38`): Tier 1 feature coverage across the two-solid-gradient-card Popover (`#popLampCard` warm amber `光感` + `#popGuardCard` cool indigo `随身` + `#popUpdateBar`), all 5 clean Dashboard tabs (`lighting`, `rhythm`, `devices`, `proximity`, `settings`), 11 collapsed-by-default `<details>` secondary menus, pruned-control absence, split lux gate (`als_gate_lux` vs `bright_lux_threshold`), and in-app auto-update (`REQ-1..REQ-7`).
- `tier2_boundaries.test.mjs` — **44 tests** (`T2-01..35`, `T2-46..54`): Tier 2 boundary values, error paths, config rollback, and edge cases (`REQ-1..REQ-7`).
- `tier3_matrix.test.mjs` — **21 tests** (`T3-01..21`): Pairwise layout & state matrix (`zh`/`en` × `light`/`dark` × `328x504`/`956x784`/`760x620` across all 5 clean tabs, `?embed=1`, Popover ↔ Dashboard sync, deep-links, secondary menu collapsible persistence, and single-column alignment on `#tab-rhythm` & `#tab-proximity`).
- `tier4_journeys.test.mjs` — **8 tests** (`T4-01..08`): Multi-step real-world user journeys (onboarding, dual-module split home & color transitions, focus/rhythm, display curves, presence & auto-update, offline LAN recovery, settings/i18n) enforcing zero `console.error`, zero `pageerror`, zero HTTP `>=500`, and zero horizontal overflow.

**Total: 127 tests across Tiers 1–4.**

## Running

```bash
# Run full E2E suite (skips browser tests gracefully if Chromium is unavailable)
node --test tests/e2e/*.test.mjs

# Run strict M1 + required Chromium gate (enforces all M1 bug fixes & new controls)
E2E_STRICT_M1=1 LUMI_REQUIRE_CHROME=1 node --test tests/e2e/*.test.mjs

# Run HTTP-only E2E suite (no Chromium required)
node --test tests/e2e/http_api.test.mjs
```

## Environment Variables

- `LUMI_CHROME_BIN` — Explicit path to Chromium / `chrome-headless-shell` executable.
- `LUMI_REQUIRE_CHROME=1` — Fail instead of skipping if no Chromium binary is found.
- `LUMI_PYTHON_BIN` — Explicit path to Python 3.11+ interpreter.
- `E2E_INCLUDE_M1=1` / `E2E_STRICT_M1=1` — Enable assertions for M1 UI fixes and controls (`Open at Login`, `data-no-busy` on secondary sliders, paired drag fix, custom focus validation, English error localization, `grp_default` alignment, etc.).
