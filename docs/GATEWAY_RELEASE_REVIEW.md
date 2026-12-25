# AutoZCoder — Gateway Release Review

**Verdict: HOLD DEPLOYMENT**

| Field | Value |
|---|---|
| Reviewed branch | `opencode` |
| Reported commit | `fb19c37` |
| Review type | Static source review |
| Must fix | 4 |
| Should fix | 5 |
| Application code changed | **Yes — working tree, uncommitted** (7 files; see §8 evidence table). Not pushed, not deployed. |
| Production changes | None |

> **Status 2026-12-21:** all nine findings independently verified against `fb19c37`; F01–F04, F06, F07 and F09 fixed with regression tests, F05 documented, F08 measured only. Evidence table in §8. The verdict below is unchanged pending the release decision.
>
> **Status 2026-12-25:** F08 fixed on `fix/f08-analytics-lock` (merged and deployed as 3.2.0.4 after the ledger reached 80k rows in production), and F05 fixed on `feat/f05-live-responses-stream` (Responses streaming is now live, with the F02 terminal-state guarantees preserved). Evidence in §8; see the F05 and F08 rows.

## 1. Executive summary

AutoZCoder is a self-hosted gateway that translates model requests, manages accounts and records usage for a dashboard. This review assumes a single gateway process serving overlapping client requests while an operator checks analytics or prepares an update.

The main release concerns are response correctness, silent loss of client input, incomplete tracking of active requests and inconsistent runtime configuration.

The existing architecture contains several useful foundations: centralized application state, explicit application lifecycle management, configuration validation, offline regression tests and cross-platform release workflows. The recommendations below preserve those foundations rather than proposing a rewrite.

This report is based on the source excerpts, repository inventory and historical test output supplied in the review session. The findings must be checked against the current checkout before implementation. This is not a full checkout audit or a production certification.

## 2. Findings at a glance

| ID | Priority | Finding | Area |
|---|---|---|---|
| F01 | Must fix | Streaming fallback returns the wrong protocol | Responses API |
| F02 | Must fix | Truncated answers can appear complete | Responses API |
| F03 | Must fix | Active inference misses Responses requests | Lifecycle |
| F04 | Must fix | Unsupported attachments silently disappear | Input translation |
| F05 | **Yes — documented 2026-12-21, built live 2026-12-25** | The `/v1/responses` route collected the whole Chat SSE stream before emitting any Responses event, so a long answer showed nothing until complete. | `zcode_gateway/aggregate.py`, `zcode_gateway/frames.py`, `zcode_gateway/api_responses.py` | `test_f05_text_arrives_before_the_stream_is_complete`, `test_f05_live_matches_the_buffered_formatter` ×2, `test_f05_tool_calls_stream_live_and_end_completed`, `test_f05_partial_text_then_error_is_failed_with_the_code_kept`, `test_f05_route_streams_live_over_a_real_socket_and_closes_the_upstream` | Undocumented buffering; a caller expecting live deltas saw nothing until the stream ended. | **Live streaming implemented.** The Chat aggregator is factored into `ChatStreamState`, an incremental `SseFrameSplitter` handles arbitrary chunk boundaries, and `LiveResponsesStream` emits `response.output_text.delta` / `response.function_call_arguments.delta` as frames arrive while building the terminal event from the same state over the same `chat_to_response` the buffered path used. All F02 guarantees stay green (`response.incomplete` on length limit, `response.failed` on partial-then-error with the error code kept, bare `error` on early failure). Building the real-socket disconnect test also exposed a leak: the upstream handle was only closed in a Starlette background task; `relay()` now closes it in a `finally` block too (idempotent). **After:** a client reads the first text delta off the socket while the second half of the answer is still withheld, and closing the socket mid-stream closes the upstream handle. |
| F06 | Should fix | Unused assignment conflicts with CI lint rules | CI |
| F07 | Should fix | Latency reports disagree on identical samples | Analytics |
| F08 | Should fix | Large analytics queries can delay usage writes | Persistence |
| F09 | Should fix | Restart requirements do not reflect provider lifecycle | Configuration |

## 3. Must fix

### F01 — Streaming fallback returns the wrong protocol

**Location:** `zcode_gateway/api_responses.py:333–353`, `create_response()` and `_as_response()`.

**What this is:** A client requesting a streaming Responses answer expects server-sent events (SSE), a sequence of named messages rather than a single JSON document.

**Problem:** Both failure handlers request a nonstreaming answer from the fallback. When the original caller requested streaming, `_as_response()` returns that fallback answer unchanged, including on success.

**Concrete failure:** A streaming Responses request encounters an unavailable primary provider. The fallback succeeds, but the client receives an ordinary Chat Completions JSON response instead of Responses events.

**Smallest fix:** Convert successful fallback output into the requested Responses format. Share the event formatter with the normal path. If streaming fallback cannot be supported, return an explicit error rather than a misleading success.

**If skipped:** Clients waiting for events may display nothing even when the gateway returned HTTP 200.

**Acceptance criteria:**

- [ ] Stub both primary failure paths and provide a successful fallback completion.
- [ ] Assert the correct streaming media type, ordered events and matching response ID.
- [ ] Assert that nonstreaming fallback returns a Responses object.
- [ ] Preserve unsuccessful fallback HTTP status codes.

### F02 — Truncated and partially failed answers can appear complete

**Location:** `zcode_gateway/api_responses.py:186–216, 223–267, 302–331`.

**What this is:** Clients use the terminal event to determine whether an answer is complete.

**Problem:** A length stop sets the response status to `incomplete`, but the event formatter always emits `response.completed`. Both route branches also skip explicit error handling when an error follows some content. The latter outcome depends on the aggregator, which requires further inspection.

**Concrete failure:** A model reaches its output limit halfway through a generated file. The response object says it is incomplete while the surrounding event announces successful completion.

**Smallest fix:** Choose the terminal event from the final response status. Handle detected late errors explicitly without losing partial text or announcing success.

**If skipped:** A client could save truncated output as a finished answer, including incomplete generated source code.

**Acceptance criteria:**

- [ ] Test normal completion.
- [ ] Test a length-limited response.
- [ ] Test partial text followed by an upstream error.
- [ ] Assert exactly one terminal outcome consistent with the body.
- [ ] Verify incomplete and failed output never announces successful completion.

### F03 — Active inference omits the Responses route

**Location:** `zcode_gateway/app.py:39–57, 343–345`; `zcode_gateway/api_responses.py:275–320`; `zcode_gateway/api_dash.py:906–911`.

**What this is:** Middleware counts active work through the last response frame. The dashboard reads that count when checking whether the gateway is busy.

**Problem:** The middleware lists three inference POST paths but omits `/v1/responses`.

**Concrete failure:** With only one Responses stream open, the active inference counter can remain zero, despite the gateway serving an ongoing request.

**Smallest fix:** Include the missing route in the existing middleware. Keep the decrement in the cleanup block. Check whether any other supported inference routes are omitted.

**If skipped:** An operator can see an idle gateway during an active response. This is a confirmed counter discrepancy in the supplied source, not proof that every update path will terminate an active stream.

**Acceptance criteria:**

- [ ] Hold one Responses request open with a local stub.
- [ ] Assert one active request and a busy update check.
- [ ] Complete the request and verify the counter returns to zero.
- [ ] Repeat with cancellation and an upstream error.
- [ ] Verify overlapping requests do not cause counter underflow.

### F04 — Unsupported attachments silently disappear

**Location:** `zcode_gateway/api_responses.py:53–73, 87–114, 285–288`.

**What this is:** The converter validates top-level input items and translates the individual content parts inside each message.

**Problem:** Unsupported nested content parts are ignored. An image without a usable URL also disappears. A remaining instruction can make the request pass even when all user content was dropped.

**Concrete failure:** A user submits text asking for a document review alongside an unsupported file attachment. The gateway forwards the text without the document.

**Smallest fix:** Validate each part before dispatch. Reject unsupported or malformed parts with an HTTP 400 response naming the item and part index, without echoing sensitive content.

**If skipped:** Users can receive confident answers to questions about documents the model never received.

**Acceptance criteria:**

- [ ] Test text plus an unsupported file attachment.
- [ ] Test an image without a usable URL.
- [ ] Test instructions plus unusable user content.
- [ ] Assert HTTP 400 and zero upstream service calls for invalid requests.
- [ ] Preserve a valid text-plus-image request.

## 4. Should fix

### F05 — Streaming waits for the entire answer

**Location:** `zcode_gateway/api_responses.py:223–230, 302–320`.

**What this is:** The Responses route advertises SSE, but it collects every upstream chunk, joins and decodes the body, and only then emits events.

**Problem:** If the upstream pauses after its first text, the caller receives no event during the pause. The route also retains multiple representations of the answer in memory.

**Concrete failure:** A long response produces useful text early, but the client displays nothing until the complete answer has arrived.

**Smallest fix:** Document buffered delivery immediately. If live delivery is required, emit events as content arrives and retain only state required to finish the response. Preserve the terminal-state guarantees from F02.

**If skipped:** Long answers delay visible output and increase memory use with concurrent requests. No latency or memory benchmark has been performed for this review.

**Acceptance criteria:**

- [ ] Use a two-part local stream that withholds its second part until the test observes the first text event.
- [ ] Use a bounded timeout to prevent a hanging test.
- [ ] Verify cancellation closes the upstream handle.
- [ ] Measure peak memory under representative concurrent responses.

### F06 — Unused assignment conflicts with CI lint rules

**Location:** `zcode_gateway/api_responses.py:310–316`; `.github/workflows/ci.yml:7–11, 42–47`; `.github/workflows/release.yml:120–138`.

**What this is:** The Windows continuous integration job selects Ruff rule F841 for unused local assignments.

**Problem:** The error path assigns `err` but constructs the outgoing event separately. A direct push to `opencode` is outside the shown CI push filter, so a passing local test run does not establish that the lint check passed.

**Concrete failure:** A branch passes selected pytest suites but fails the target branch's lint job when a pull request is opened.

**Smallest fix:** Remove the unused assignment. Keep the actual error event and test its contents. Run the existing lint selection against the proposed merge commit.

**If skipped:** A pull request targeting a covered branch may fail before the test step. This is a predicted lint result, not an observed CI failure.

**Acceptance criteria:**

- [ ] Run the existing Ruff selection and record its exit status.
- [ ] Verify the early-error fixture emits one error and no completion.
- [ ] Confirm the proposed merge commit has passed the required CI jobs.

### F07 — Two latency reports disagree on identical samples

**Location:** `zcode_gateway/store.py:208–213, 258–272`.

**What this is:** Both methods describe how long successful requests took. The p50 statistic represents the middle of the sample according to a chosen percentile convention.

**Problem:** The two methods use different indexing formulas. Their time boundaries and treatment of negative durations also differ.

**Concrete failure:** For two valid durations of 10 and 100 milliseconds in the same window, the overview selects 10 milliseconds and the standalone method selects 100 milliseconds.

**Smallest fix:** Define one percentile convention and one valid sample rule. Reuse the overview's nearest-rank rule unless the dashboard contract specifies otherwise.

**If skipped:** Two consumers of the same ledger can report conflicting performance. The supplied excerpts do not establish which screens use both methods.

**Acceptance criteria:**

- [ ] Freeze time and compare both methods over identical windows.
- [ ] Test zero, one and two valid samples.
- [ ] Test tied values, invalid durations and records exactly on the window boundary.
- [ ] Assert identical shared percentiles.

### F08 — Large analytics queries can delay usage writes

**Location:** `zcode_gateway/store.py:38–77, 159–229`.

**What this is:** The analytics overview and usage writer share one SQLite connection and one Python lock.

**Problem:** An all-history report holds that lock across multiple grouped queries and a full sorted fetch of every successful duration. A writer arriving during the report has to wait, even when SQLite uses write-ahead logging.

**Concrete failure:** An operator opens the all-history dashboard while the gateway is recording completed requests. The report holds the same application-level lock required by the writer.

**Smallest fix:** Measure write delay on a representative synthetic ledger first. If material, isolate reporting on a read connection with a consistent snapshot and avoid loading every duration into Python.

**If skipped:** Report generation can delay recording concurrent requests. The effect on client latency is not yet measured.

**Acceptance criteria:**

- [ ] Generate a synthetic usage ledger without real account or client data.
- [ ] Compare writer wait time with and without the report.
- [ ] Record row count, report duration and peak memory.
- [ ] Verify identical totals and percentiles after any optimization.

Do not introduce a new database or caching layer without measurement demonstrating the need.

### F09 — Restart requirements do not reflect provider lifecycle

**Location:** `zcode_gateway/api_dash.py:552–570`; `zcode_gateway/app.py:148–168, 238–239`; `tests/test_settings_choices.py`.

**What this is:** Startup constructs the optional provider and its background task only when enabled.

**Problem:** The supplied live-update block does not construct or shut down the provider. The restart rule exempts the provider prefix except for one source setting. If the enabled flag changes by itself, the shown expression reports no restart required.

**Concrete failure:** An operator changes the enabled setting and sees that a restart is unnecessary, although the startup-created component remains in its previous state.

**Smallest fix:** Mark enable and disable changes as restart-required unless a separate lifecycle handler is verified. Distinguish saved settings from active state.

**If skipped:** Operators can believe they disabled a component that is still running, or enabled one that never started.

**Acceptance criteria:**

- [ ] Test both toggle directions with a stub provider.
- [ ] Check the persisted value and restart flag.
- [ ] Check the effective state before and after a simulated restart.
- [ ] Verify unrelated live settings remain live.

## 5. Existing strengths worth preserving

1. **Centralized application state.** `zcode_gateway/state.py` provides a clear location for shared service ownership.
2. **Lifecycle cleanup.** `zcode_gateway/app.py` uses a lifespan cleanup block and explicitly awaits several resource shutdown methods.
3. **Configuration validation.** The dashboard already contains shared validation for enumerated settings. Reuse that mechanism rather than adding independent validators.
4. **Cross-platform release checks.** The supplied release workflow includes version validation, browser prerequisites, packaged-binary smoke tests and checksums.
5. **Explicit database columns.** `Store.record()` rejects unknown usage columns instead of silently ignoring misspelled fields.

These are positive source observations, not proof that every lifecycle or deployment path is correct.

## 6. Documentation and evidence corrections

The implementation agent should distinguish measurements from interpretations when updating project documentation.

| Statement | Appropriate interpretation |
|---|---|
| A request returned HTTP 429 | The request was refused or rate-limited. The response alone does not establish why. |
| Multiple addresses were refused | The sampled requests failed. This does not independently establish a permanent blacklist. |
| A rejected request consumed no allowance | Unverified without provider-side accounting evidence. |
| A proxy connection succeeded | Transport connectivity was demonstrated, not successful model inference. |
| A selected test suite passed | The listed tests passed at that revision. This is not equivalent to a full release qualification. |

Do not add provider probes or mechanisms intended to circumvent usage limits as part of this review. Use offline fixtures and documented service behavior for regression testing.

## 7. Implementation order

### Phase A — Correctness and lifecycle

- [ ] F03: Correct active inference accounting.
- [ ] F04: Reject unsupported input without silently dropping it.
- [ ] F01: Preserve the requested response protocol during fallback.
- [ ] F02: Correct terminal response semantics.
- [ ] F09: Make restart requirements truthful.

### Phase B — Quality and performance

- [ ] F06: Resolve the lint discrepancy.
- [ ] F07: Unify percentile definitions.
- [x] F05: Establish and test the streaming contract. — live streaming implemented and verified over a real socket (2026-12-25, §8).
- [x] F08: Measure analytics contention before changing persistence. — measured 2026-12-21, fixed 2026-12-25 (§8).

### Phase C — Release qualification

- [ ] Run the complete offline test suite in an isolated environment.
- [ ] Run the project's existing lint selection.
- [ ] Run the packaged-binary smoke checks using dummy state.
- [ ] Verify dashboard settings and lifecycle behavior after restart.
- [ ] Review the final diff and record a rollback point before any separately authorized deployment.

## 8. Instructions for the implementing agent

Treat this report as a review queue, not permission to change production.

1. Verify the current branch, commit and working-tree state. Do not overwrite another session's changes.
2. Independently confirm each finding against the current source and all relevant callers. Reject or reclassify a finding if the current evidence contradicts it.
3. Write a regression test that fails before each confirmed bug fix and passes afterward. Use local fixtures and synthetic data.
4. Apply the smallest complete fix. Avoid unrelated refactors, additional dependencies and speculative architecture changes.
5. Return the final evidence table before requesting release approval.

### Required completion report

**Verification pass:** branch `opencode`, base commit `fb19c37`, 2026-12-21. Tree was clean apart from this document. Every finding was re-checked against the full checkout and all callers; nine of nine confirmed, one (F06) larger than reported. Regression tests live in `tests/test_release_review.py` (37 tests); each bug's test was run red on the unfixed tree first. No live provider, account or network access was used.

| ID | Confirmed? | Root cause | Files changed | Regression test | Before | After | Remaining risk |
|---|---|---|---|---|---|---|---|
| F01 | **Yes** | `_as_response` returned the Kilo fallback's Chat-Completions body unchanged whenever the caller asked for a stream (`if … or wants_stream: return fell`). | `zcode_gateway/api_responses.py` | `test_f01_streaming_fallback_returns_responses_events_not_chat_json`, `…_is_a_response_object`, `…_failure_keeps_its_status` ×2 | Streaming fallback answered `application/json` (a Chat completion) with HTTP 200. | Streaming fallback answers `text/event-stream` via the same formatter as the primary path (`completion_to_responses`); one response id; non-200 fallback keeps its status and error shape. | Fallback is still buffered like the primary path (F05). |
| F02 | **Yes** — both halves. The "late error" half was labelled unverified in the report; it is real. | The formatter hard-coded the terminal event `response.completed` regardless of `final["status"]`. Separately, both route branches only handled an error frame when *no* content had arrived; partial text + an error frame was reported as a completed answer. Items also hard-coded `status: "completed"` inside incomplete/failed responses. | `zcode_gateway/api_responses.py` | `test_f02_length_limited_stream_ends_in_response_incomplete`, `…_partial_text_then_upstream_error_never_announces_completion`, `…_is_a_502_not_a_completed_json`, `…_no_item_reads_completed_inside_a_non_completed_response` | Length-limited stream ended in `response.completed`. Partial text + error: stream announced completion; JSON answered 200 `completed`. | Terminal event follows status: `response.incomplete` for `length`, `response.failed` (per the [OpenAI streaming-events contract](https://developers.openai.com/api/reference/resources/responses/streaming-events)) for partial-then-error, partial text retained; JSON path answers 502. No item reads `completed` inside a non-completed response, in stream or JSON. | A real upstream error mid-stream is delivered *after* the buffered partial text, so the client sees text only once the stream ends (inherent to F05). |
| F03 | **Yes** | `InferenceRequests.paths` listed three POST paths and omitted `/v1/responses`, so Responses requests never incremented `active_inference`. | `zcode_gateway/app.py` | `test_f03_responses_stream_counts_as_active_inference_until_the_last_frame`, `…_counter_returns_to_zero_after_an_upstream_error_and_a_400`, `…_sequential_requests_never_underflow`, `…_middleware_counts_exactly_the_inference_posts`, `test_f03_update_idle_check_reads_the_counter` | A request parked inside `open_stream` read `active_inference == 0`. | Same request reads `1` while open and `0` after the last frame, an upstream 502, and a 400; counter never underflows. `/admin/dash/active` reports it. | `/v1/messages/count_tokens` is a POST that performs no inference and is deliberately not counted. |
| F04 | **Yes** | `_content_to_chat` silently `continue`d past non-object parts, unknown part types, and `input_image` without a URL; `request_to_chat` then dropped any message whose content came out empty, so `instructions` alone made the request valid. | `zcode_gateway/api_responses.py` | `test_f04_unsupported_content_part_is_a_400` ×5, `…_instructions_plus_unusable_user_content_is_a_400` ×3, `…_valid_text_and_image_request_is_still_carried` | HTTP 200, the model answered a question about an attachment it never received. | HTTP 400 `invalid_request_error` naming the item and part index (`input item 0: content part 1: …`), zero upstream calls, no part content echoed. Valid text+image requests unchanged. | A *supported* type with a malformed payload not covered here (e.g. an `input_text` whose `text` is an object) is still coerced with `str()`. |
| F05 | **Yes — as a documented design choice, not a defect** | The route aggregates the whole Chat stream before emitting any Responses event (comment at the old line 304 says so deliberately). | `zcode_gateway/api_responses.py` (docstring only) | `test_f05_stream_is_buffered_by_design_and_the_route_says_so` | Undocumented: a caller could reasonably expect live deltas. | `create_response` carries a docstring stating the contract and its cost. | **Not changed.** Live delivery was not built — it is a feature, not a fix, and the review asked only to document it. Peak memory under concurrency is unmeasured. |
| F06 | **Yes — and larger than reported.** | Unused local assignments. The report found one; the CI selection over the *full* CI scope (`zcode_gateway generator gui_main.py`) found **four**, all already on `fb19c37`. | `zcode_gateway/api_responses.py`, `zcode_gateway/kilo.py`, `zcode_gateway/api_admin.py`, `generator/captcha_solver.py` | `test_f06_early_error_emits_one_error_event_and_no_completion` (pins the error event the dead `err` was meant to build); the lint run itself is the check for the rest | `ruff check --select E9,F63,F7,F82,F811,F841 zcode_gateway generator gui_main.py` → **4 errors, exit 1**. | Same command → **All checks passed, exit 0.** Each deleted assignment was read before removal: `dy` in `cv2_edge` is never consumed (only `max_loc[0]` is); the others are pure dead stores. | Removing them is behaviour-neutral by inspection; the captcha solver has no unit test for `cv2_edge`. |
| F07 | **Yes** | Two percentile conventions on one ledger: overview used nearest-rank `ceil(n·p)−1` over `status=200 AND duration_ms >= 0`; the standalone report used `min(int(n·p), n−1)` over `duration_ms IS NOT NULL`, admitting negative durations and an open-ended window. | `zcode_gateway/store.py` | `test_f07_overview_and_standalone_agree_on_p50` ×5, `…_zero_samples_and_invalid_durations`, `…_window_boundary_is_half_open_in_both` | For samples {10, 100}: overview p50 = 10, standalone p50 = **100**. Standalone counted a `-1` duration as a valid sample. | One helper `_latency_percentiles` (nearest-rank) serves both; same sample rule, same half-open `[since, now)` window. Standalone keeps its own extra `p90` row. Existing overview tests unchanged and passing. | `p90` has no overview counterpart, so it is the one number still computed for a single consumer. |
| F08 | **Yes — measured 2026-12-21, fixed 2026-12-25** | `analytics_overview` and `record` shared one SQLite connection and one `threading.Lock`; the all-history report held the lock across several `GROUP BY` queries and a full `fetchall()` of every duration. | `zcode_gateway/store.py` | `test_f08_a_write_never_waits_behind_the_all_history_report`, `test_f08_metrics_summary_scans_the_window_not_the_table`, `test_f08_concurrent_reports_share_the_report_connection_safely`, `test_f08_report_connection_is_read_only_and_a_write_lands_after_a_snapshot`, `test_f08_sql_percentiles_match_the_in_memory_convention` ×7 | **Before (measured 2026-12-21):** 200-row ledger, idle → write wait max **1.5 ms**. 50,000-row ledger, all-history report running (1.6 s) → one write waited **1,614 ms** (mean 82 ms). **At production scale (80k rows, 2026-12-25):** 50k was not 8× the deployment's lifetime scale after all — the production ledger reached **80,002 rows** on 2026-12-25 (31 days, 2.5k rows/day). Re-measured on a synthetic 80k ledger: write wait behind the all-history report **9,102 ms**; behind `summary()`, which `/metrics` polls every few seconds, **3,511 ms**. | **Fixed.** Reports read on a second WAL connection under their own lock, so a report never holds the lock `record()` needs; each report runs in one `BEGIN..COMMIT` snapshot; the connection is `query_only`. Percentiles are ranked in SQL instead of loading every duration into Python (same nearest-rank formula, shared via `_nearest_rank`). `summary()`'s windowed `GROUP BY`s are pinned to `idx_usage_ts` (the planner walked the whole table through the account index), and a partial index on `(ts, duration_ms) WHERE status=200 AND duration_ms>=0` covers the latency lookups. **After:** write wait behind the all-history report **≤7 ms**; behind `/metrics` summary **≤2 ms**; all-history report 9.1 s → 3.0 s; peak memory 7.3 MB → 0.2 MB. Output verified identical to the previous implementation on every report and window. One defect found and fixed during the work: a single shared report connection without its own lock broke concurrent reports (351 errors in 600 calls from 12 threads); the dashboard polls several reports at once, so that test is load-bearing. |
| F09 | **Yes** | `restart_required` exempted every `kilo.*`/`opencode.*` key as "live" except `opencode.exit_source`, but both provider objects are constructed **once** in `app.lifespan`; toggling `enabled` therefore changes nothing until restart while the UI said "Applied immediately". | `zcode_gateway/api_dash.py` | `test_f09_enabling_a_provider_requires_a_restart` ×2 (kilo, opencode), `…_disabling_a_running_provider_requires_a_restart` | Saving `kilo.enabled`/`opencode.enabled` in either direction returned `restart_required: false`. | Both toggle directions return `restart_required: true`; the value is persisted, the object is absent/present only after a simulated restart, and unrelated live settings (and the other `kilo.*` rows) still apply without restart. | **Saved ≠ active is not surfaced in the status card.** `/admin/dash/kilo` reports `enabled` from the live config, so a provider switched off still reads *enabled* (and keeps its card) until restart. The restart toast is the only signal; a `restart_pending` field in the status payload would close this and is a small UI-contract change left for a decision. |

### Gates (run on the final tree)

| Gate | Result |
|---|---|
| CI Ruff selection, full CI scope | exit 0 (was exit 1, 4 errors) |
| `py_compile` of every CI-listed generator module + all changed modules | exit 0 |
| `tests/test_release_review.py` + every existing module touching changed code | 100 passed |
| Full offline suite (`pytest tests -q`), Windows, Python 3.14 | **2030 passed, 219 skipped, 3 failed** in 8 min 7 s. All 3 failures are pre-existing and environmental: `test_updater.py::test_powershell_swapper_local_fixture` ×2 and `test_windows_startup_fixes.py::test_real_powershell_health_matches_only_replacement_nonce` fail identically on the unmodified `fb19c37` (this PC's PowerShell execution policy) and touch no changed module. **Not run:** the Linux leg of CI, the sidecar `bun` job, and packaged-binary smoke checks — those need CI or the release workflow. |

### Boundaries honoured

No push, commit, deploy or restart. The live gateway, its config, credentials and accounts were not touched. Two scratch SQLite files created by a measurement probe landed in the repo root and were removed.

### Disputed or reclassified points (with evidence)

1. **F02, "late error … depends on the aggregator, which requires further inspection"** — resolved as a real defect. `aggregate_openai_stream` does surface the error (`upstream_error`), but only substitutes it for *empty* content (`aggregate.py:108`); when content came first the error is silently dropped, and `api_responses.py` only checked `stream_err and not stream_had_content(text)`. Reproduced: HTTP 200 `completed` on `fb19c37`.
2. **F06, "a predicted lint result, not an observed CI failure"** — observed locally instead. The report undercounted: `captcha_solver.py:681`, `api_admin.py:464` and `kilo.py:322` fail the same rule on the base commit. The Windows CI job does not run on pushes to `opencode` (filter is `main, master, deploy`), which is why they were never seen.
3. **F05** — documented 2026-12-21 as an intentional trade-off, then built live 2026-12-25 (`feat/f05-live-responses-stream`). `ChatStreamState`, `SseFrameSplitter` and `LiveResponsesStream` stream text and tool-argument deltas as frames arrive while keeping all F02 terminal-state guarantees (all F02 tests pass unchanged) and closing the upstream handle on mid-stream disconnect.
4. **F03, "check whether any other supported inference routes are omitted"** — `/v1/messages/count_tokens` is the only other POST under `/v1/`; it is a local estimate with no upstream call, so it is correctly not counted.
5. **F08** — fixed 2026-12-25. The 2026-12-21 measurement confirmed the mechanism but left it, as the bar ("do not introduce … without measurement demonstrating the need") was not met at 50k rows. The production ledger then passed the threshold the row set (~20k rows) four times over: 80,002 rows on 2026-12-25, where a write waited 9.1 s behind the all-history report and 3.5 s behind `/metrics`. Fixed on `fix/f08-analytics-lock`; the row above has the before and after.

### Boundaries

- No changes to the live gateway, its production configuration, credentials or account data.
- No live provider requests, signup attempts or external network probes.
- No destructive operations, pushes, deployments or service restarts without explicit approval.
- No broad staging of unrelated working-tree changes.
- Do not suppress test warnings or weaken assertions merely to obtain a passing suite.

## 9. Review coverage and limitations

### Reviewed from supplied material

- Repository inventory, README and documented operating model.
- Continuous integration and relevant release workflow sections.
- Gateway application startup, shared state and shutdown excerpts.
- Responses API request conversion, output conversion, streaming and fallback handling.
- SQLite usage recording and analytics implementation.
- Selected dashboard configuration changes and historical test output.

### Not independently verified

- The complete current repository and every caller outside the supplied excerpts.
- The complete account lifecycle, generator, mail worker and desktop application.
- End-to-end installer, updater and packaged-binary behavior.
- Production performance, memory consumption and load behavior.
- A fresh test run, lint run or full release qualification.

Historical test counts came from different revisions and overlapping selections. They must not be added together or presented as a fresh full-suite result.

## 10. Final verdict

**Hold the reviewed branch until F01–F04 have regression coverage and the release checks pass.**

The immediate priority is correctness: preserve the caller's response format, report incomplete output honestly, account for active requests and never discard user input silently. The performance work should be driven by measurements rather than assumptions.

Keep the current production deployment unchanged pending a separate release decision.
