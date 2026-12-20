# OpenCode Free — acceptance (2026-12-20)

Branch: `opencode` @ `6a835f8` pushed. Box run was **not** a clean git checkout of a named commit: `/opt/autozcoder/oc-test` was synced by tar (zcode_gateway/tests/docs/config/scripts/tools) from the local working tree after 8545776 fixes, then `zcode_gateway/notify.py` was scp'd manually before the acceptance run. Exact box tree = unknown beyond those synced files; acceptance imported from that oc-test tree.
Box: `167.235.243.103` (`/opt/autozcoder/oc-test`, venv `.venv`, Bun `/root/.bun/bin/bun`).
Live gateway untouched: `MainPID=614464 NRestarts=0` (checked before and after).
Window (observed, not predicted): last 429 was 10:12 UTC retry-after 3696s (would suggest ~11:14 UTC). **That prediction was wrong.** At 11:18 UTC (lead independent re-check, 6.5 h gap since previous probes) direct AND fresh exits 20145/20250/20260 all answered 429 with retry-after 3648–4491 s, including never-touched exits. The allowance is not a simple rolling window that waiting clears; it appears exhausted on the Hetzner IP and across the sampled pool. "Wait for retry-after" is not reliable advice. Acceptance ran at 11:14:30 UTC (one pass, no retries) and measured yield 0/5.

## Commands (exact)

```sh
# sync
tar --exclude='__pycache__' -czf /tmp/oc-small.tar.gz zcode_gateway tests docs config.example.yaml pytest.ini requirements scripts tools
scp -i ~/.ssh/azc_ed25519 -o BatchMode=yes /tmp/oc-small.tar.gz root@167.235.243.103:/tmp/oc-small.tar.gz
ssh -i ~/.ssh/azc_ed25519 root@167.235.243.103 "cd /opt/autozcoder/oc-test && tar -xzf /tmp/oc-small.tar.gz"

# tests
cd /opt/autozcoder/oc-test && .venv/bin/python -m pytest tests/test_settings_choices.py -q
cd /opt/autozcoder/oc-test && .venv/bin/python -m pytest -q

# acceptance (script at /tmp/oc_accept.py, not committed; waits for window then runs)
cd /opt/autozcoder/oc-test && nohup .venv/bin/python -u /tmp/oc_accept.py > /tmp/oc-accept.out 2>&1 &
```

## Suite

| suite | result |
|---|---|
| `pytest tests/test_settings_choices.py -q` | PASS — 9 passed, 1 warning, 3.78s |
| `pytest -q` (full) | 2007 passed, 5 failed, 142 skipped, 2 warnings, 202.97s |

Failures (none caused by opencode changes):
- `tests/test_captcha_labels.py::test_every_drag_saves_its_raw_pair` — `ModuleNotFoundError: No module named 'PIL'` (env; no Pillow in box venv).
- `tests/test_captcha_labels.py::test_label_row_joins_its_image_by_stamp` — same `PIL` missing (env).
- `tests/test_captcha_vote.py::test_energy_methods_report_the_table_weight` — same `PIL` missing (env).
- `tests/test_pr2_regressions.py::test_breaker_and_notification_episode_dedupe` — `emit()` returned `None` on no-webhook path (pre-existing; fixed as `51e365c`, test passes after fix).
- `tests/test_deployment_audit.py::test_release_checksum_manifest_tolerates_crlf` — `stage_release` bash script returned exit 1 (env/pre-existing; not opencode-related; stderr swallowed by test harness).

## Acceptance criteria

| criterion | status | evidence |
|---|---|---|
| 20 consecutive 200s across 5 distinct exits on 3 models | **FAIL** | 0 consecutive 200s. 5/5 exits returned 429 on first request; script stopped at 5 (all spent). |
| 1 unknown-model 404 | **PASS** | `_opencode_chat` → status 404, `{"error":{"code":"model_not_found","message":"unknown OpenCode model: opencode/no-such-model-xyz",...}}` |
| toggle-off passthrough (`enabled: false` → ZCode path) | **PASS** | real wiring: `state.opencode is None` when disabled → `_opencode_chat` returns `None`; router falls through. (`OpenCode(..., enabled=False).enabled == False` confirmed) |
| SSE relay arrives incrementally (not one body) | **PASS** | `sse_frames()` yielded 4 chunks; first→last delta 0.00009s; code path `StreamingResponse(sse_frames(text))` (not `iter([text.encode()])`). Note: shim still fetches full upstream body (`res.text()`); incrementality is Python-side frame relay. |

## Per-exit yield (THE NUMBER)

Catalog: 200 OK. Version refreshed: `2.6.6`. Models available (free): `big-pickle`, `mimo-v2.6-flash-free`, `deepseek-v4.1-flash-free`, `iceman-free`, `nemotron-3.5-super-vl-free`, `jev-1.13-free`, `nemotron-3.5-lightning-free`, `hy4-flash-free`, `subq-savant-1.4-free`, `muse-ember-1.1-free`, `flint-v1.1-free`.

Exits chosen (past burned range ~20140, from `/opt/zc-xray/selected.json`): 20145, 20160, 20180, 20200, 20220.

| exit port | exit ip | 200 | 429 | other | total | retry-after (s) |
|---:|---|---:|---:|---:|---:|---:|
| 20145 | 64.204.212.149 | 0 | 1 | 0 | 1 | 3970 |
| 20160 | 158.173.197.143 | 0 | 1 | 0 | 1 | 4112 |
| 20180 | 185.176.204.133 | 0 | 1 | 0 | 1 | 3901 |
| 20200 | 212.17.233.191 | 0 | 1 | 0 | 1 | 4125 |
| 20220 | 193.29.139.137 | 0 | 1 | 0 | 1 | 3699 |
| **TOTAL** | | **0** | **5** | **0** | **5** | |

Yield: **0 200s / exit** (5 exits sampled). All 429 on first touch, `FreeUsageLimitError`, retry-after 3699–4125s.

## Not proven

- 20 consecutive 200s (blocked by zero yield; no fresh exit produced a 200).
- Real upstream SSE incrementality end-to-end (shim reads full body; Python relay is incremental by frame).
- Any per-exit yield > 0 on this date/window.
- `tests/test_deployment_audit.py::test_release_checksum_manifest_tolerates_crlf` root cause (env/pre-existing, not investigated).

## Verdict

**Do not deploy.** Yield is 0/exit on 5 fresh exits past the burned range; rotation is near-useless. The module code/shim works as designed (404, toggle-off, SSE frame relay, version refresh, settings surface), but the free-tier gate leaves no usable allowance per exit in this pool.

## How to revisit

- Only if OpenCode changes its free-tier allowance policy (documented change or observed behavior change).
- One request to **one** fresh exit, nothing more. Record status + retry-after + exit IP/port. Do not probe a pool.
- Do not "wait for retry-after" as a plan; the 11:18 UTC re-check showed 429 with 3648–4491s retry-after after a 6.5 h gap on direct and never-touched exits.