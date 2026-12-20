# OpenCode branch — review/fix report (for LEAD)

**Status:** fixed + pushed to `origin/opencode` (`3e1de6e`, `d2ae8f8`, `4341776`). **Not deployed.** No live probes burned.

## Defects (6/6 confirmed, 0 rejected)
1. **`opencode.py` dead code + wrong free-model filter (CONFIRMED, fixed).** Dropped unused `json`/`Path` imports and never-raised `OpenCodeLimit`. Replaced regex-only `-free$` filter with `_is_free()`: accepts `cost.input.price==0 && cost.output.price==0` (covers `big-pickle`, which has no `-free` suffix) and keeps `-free` suffix as fallback. (`zcode_gateway/opencode.py`, `tests/test_opencode.py`)
2. **`refresh_version()` never called; UA freezes at 2.6.5 (CONFIRMED, fixed).** Added `opencode_version_loop()` (refreshes immediately, then every `UPDATE_EVERY_S`) and started it from lifespan when `opencode.enabled`. (`zcode_gateway/app.py`)
3. **Dead per-port httpx client cache (CONFIRMED, fixed).** Removed unused `client_for()`, `_clients`/`_retired`, and dead cleanup in `aclose()`; Bun shim remains the only transport. `opencode_http` kept (catalog refresh uses it). (`zcode_gateway/opencode.py`)
4. **SSE streamed as one chunk (CONFIRMED, fixed).** `_opencode_chat` now relays via `sse_frames()` (frame-by-frame, cooperative yield) instead of `StreamingResponse(iter([text.encode()]))`. (`zcode_gateway/opencode.py`, `zcode_gateway/api_openai.py`)
5. **Spent/recovery bell skipped in single-address (non-rotating) setups; weak test (CONFIRMED, fixed).** `note_limit()` now emits spent bell in non-rotate mode too; `note_success()` clears `_was_all_spent` and emits recovery (was already correct for rotate mode). Replaced the always-true assertion (`if center.events else True`) with real bell+recovery assertions and added non-rotate coverage. (`zcode_gateway/opencode.py`, `tests/test_opencode.py`)
6. **No dash status/test endpoints (CONFIRMED, fixed).** Added `GET /admin/dash/opencode` and `POST /admin/dash/opencode/test`, mirroring Kilo. Settings schema untouched. (`zcode_gateway/api_dash.py`)

## Extra findings (not changed)
- `zcode_gateway/app.py` shutdown nests `kilo.aclose()`/`opencode.aclose()` inside `if *_http is not None` — shim cleanup would be skipped if the http client were ever absent. (low risk; mirrors existing shape)
- `opencode_test`/`kilo_test` annotated `-> dict` but return `Response` (mirrored existing pattern).

## Verification
- Local (Windows): `python -m pytest tests/test_opencode.py -q` → **21 passed**. `python -m py_compile` OK for all changed modules.
- Not run (blocked by environment/policy): `tests/test_settings_choices.py` (no `fastapi` in this Windows env), full suite, and the **box acceptance** (requires gateway box + probe budget).

## Box acceptance still required (per spec, once, budgeted)
Run on box `/opt/autozcoder/oc-test` (zip→scp→run there; never on Windows; Bun `/root/.bun/bin/bun`):
1. `pytest tests/test_opencode.py tests/test_settings_choices.py -q` (and full suite as you normally do).
2. One acceptance pass: **20 consecutive 200s across 5 distinct exits on 3 models**, **one unknown-model 404**, and **SSE relay arriving incrementally**.
3. Report **per-exit yield** (200s vs 429s per fresh exit). Decision gate: under ~5 200s/exit makes rotation near-useless.

**Next action (≤2 min):** decide whether to run the box round-trip now (prep zip/scp commands) — do **not** probe repeatedly; measure a fresh exit’s yield once.