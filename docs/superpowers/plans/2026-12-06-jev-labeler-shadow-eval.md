# Jev-as-Labeler Shadow Evaluation (Phase A) Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Build an offline harness that evaluates TypeSafe Jev as an authoring-time gold-label oracle against the existing corpus, gated behind a pilot smoke-slice, without touching the shipped matcher runtime.

**Architecture:** A standalone spike package (`spikes/jev_labeler/`) that joins corpus contexts to gold labels by `corpus_id`, builds a Jev request per row (`state` = redacted context, `criteria` = catalog agent descriptions), calls the hosted Jev API behind a thin client, and scores predictions against human gold (routing-correctness + per-axis agreement + calibration). A pilot stage (A0) validates the mechanism on ~20 rows before the full run. Nothing is imported by `src/claude_wayfinder/` — this is evaluation, not runtime.

**Tech Stack:** Python 3.11/3.12 (`./.venv/Scripts/python.exe`), `uv` for packages, `pytest`, `httpx` (or `urllib`) for the Jev client, existing `src/claude_wayfinder/match/_catalog.py` for catalog loading.

**Spec:** `docs/superpowers/specs/2026-12-06-jev-labeler-shadow-eval-design.md`

## Global Constraints

- **Interpreter:** `./.venv/Scripts/python.exe`; packages via `uv pip`. Never bare `python`.
- **Never touch the runtime.** No edits under `src/claude_wayfinder/`; `spikes/jev_labeler/` must not be imported by the shipped package.
- **Secret handling:** API key read only from `os.environ.get("JEV_API_KEY")`. Never hardcoded, never a default, never printed/logged/written to any file or report.
- **Privacy:** only redacted context fields may be sent to the network. A redaction guard must run before any request leaves the process.
- **Correctness-vs-gold is the primary metric**, not agreement-with-kernel.
- **Reproducibility caveat:** pin the Jev model id (`jev-latest` value at run time) and run date in the report; treat results as a dated snapshot.
- **Scope to judgments:** Jev predicts agent selection (+ optional `delegate`/`self_handle`). Never `needs_more_detail` or `mixed_content`.
- **Two gates:** pilot (mechanism-validity) must pass before the full run; final GO/NO-GO (RC ≥ ~0.74, monotonic calibration) decides the verdict.

## Review Focus

- **Join miss** — a `corpus_id` in gold with no matching context row (or vice versa): skip with a logged reason and a count, never crash. (Task 1)
- **Unknown/malformed Jev response** — returned agent not in the catalog, or a missing `choice`/`confidence` field: reject gracefully, count as an error row, never silently mislabel. (Task 3)
- **API failure mid-batch** — network error / rate-limit / timeout: bounded retry then fail the single row, never hang the batch. (Task 3)
- **Unredacted field** — a raw value that should have been stripped reaches the request builder: the redaction guard raises before the client is called. (Task 2)
- **Confidence out of range / absent** — a primitive returns no or an invalid confidence: calibration binning excludes it with a count, never crashes. (Task 4)

---

### Task 1: Corpus loader — join contexts↔gold, redaction guard, pilot sampler

**Files:**
- Create: `spikes/jev_labeler/__init__.py`, `spikes/jev_labeler/_corpus.py`
- Test: `tests/test_jev_labeler/test_corpus.py`

**Interfaces:**
- Produces:
  - `@dataclass Row(corpus_id:int, task_description:str, file_paths:list[str], agent_mentions:list[str], tool_mentions:list[str], command_prefix:str|None, gold_agent:str, domain:str, posture:str, is_any:bool, confidence:str, disputed:bool)`
  - `load_rows(contexts_path:str, gold_path:str) -> tuple[list[Row], list[int]]` — returns joined rows and the list of `corpus_id`s that failed to join.
  - `assert_redacted(row:Row) -> None` — raises `RedactionError` if any field matches a secret/PII pattern.
  - `pilot_slice(rows:list[Row], n:int=20, *, seed:int=0) -> list[Row]` — deterministic stratified sample across `gold_agent`, biased to include `build` posture and `research`.

- [ ] **Step 1: Write failing tests** — `test_join_by_corpus_id_pairs_context_and_gold`, `test_join_miss_is_reported_not_raised`, `test_assert_redacted_raises_on_planted_secret`, `test_pilot_slice_is_deterministic_and_stratified`. Use small inline fixtures mirroring the real schemas (`{"corpus_id":.., "input":{...}}` for contexts; `{"corpus_id":.., "domain":.., "posture":.., "gold_agent":.., ...}` for gold).
- [ ] **Step 2: Run** `./.venv/Scripts/python.exe -m pytest tests/test_jev_labeler/test_corpus.py -v` — Expected: FAIL (module not found).
- [ ] **Step 3: Implement** `_corpus.py` with the interfaces above. `load_rows` reads both jsonl files, indexes gold by `corpus_id`, joins, collects unmatched ids. `assert_redacted` checks each string field against a small deny-pattern set (keys/tokens, absolute home paths, emails). `pilot_slice` sorts by `corpus_id` then stratified-samples deterministically.
- [ ] **Step 4: Run tests** — Expected: PASS.
- [ ] **Step 5: Commit** — `test(jev): corpus join + redaction guard + pilot sampler` / `feat(jev): corpus loader`.

---

### Task 2: Request builder — context row → Jev request

**Files:**
- Create: `spikes/jev_labeler/_request.py`
- Test: `tests/test_jev_labeler/test_request.py`

**Interfaces:**
- Consumes: `Row` (Task 1); `assert_redacted` (Task 1); agent `{name: description}` map (loaded via `src/claude_wayfinder/match/_catalog.py`).
- Produces:
  - `build_state(row:Row) -> str` — composes the redacted dispatch context into Jev `state` text.
  - `build_agent_criteria(catalog_agents:dict[str,str]) -> dict[str,str]` — Choice `criteria` map {agent_name: description}, excluding non-delegatable targets.
  - `build_request(row:Row, criteria:dict[str,str], *, model:str) -> dict` — full Jev request body (`model`, `state`, `questions`). Calls `assert_redacted(row)` first; raises before returning if redaction fails.

- [ ] **Step 1: Write failing tests** — `test_build_state_includes_task_and_signals`, `test_criteria_excludes_self_handle_and_mixed_content_targets`, `test_build_request_calls_redaction_guard_first` (planted-secret row raises, no body returned), `test_request_shape_matches_jev_choice_schema`.
- [ ] **Step 2: Run** `pytest tests/test_jev_labeler/test_request.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `_request.py`. `build_agent_criteria` filters the catalog agent map to delegatable agents. `build_request` composes a single Choice question over agent names with the criteria map, after `assert_redacted`.
- [ ] **Step 4: Run tests** — Expected: PASS.
- [ ] **Step 5: Commit** — `feat(jev): request builder with redaction guard`.

---

### Task 3: Jev client — env key, HTTP, typed-response parse (network boundary)

**Files:**
- Create: `spikes/jev_labeler/_client.py`
- Test: `tests/test_jev_labeler/test_client.py` (HTTP fully mocked — no real network in tests)

**Interfaces:**
- Consumes: request body (Task 2).
- Produces:
  - `@dataclass Prediction(agent:str, confidence:float, probabilities:dict[str,float], raw:dict)`
  - `@dataclass JevError(corpus_id:int, kind:str, detail:str)`
  - `class JevClient.__init__(self, *, model:str, timeout:float=10.0)` — reads `JEV_API_KEY` from env; raises `MissingKeyError` if absent.
  - `JevClient.classify(self, body:dict, valid_agents:set[str]) -> Prediction` — POSTs, parses the typed choice, validates the returned agent is in `valid_agents`; raises `MalformedResponse` on bad shape; bounded retry (e.g. 2) on transient HTTP/timeout then raises `ApiError`.

- [ ] **Step 1: Write failing tests** — `test_missing_key_raises`, `test_parse_well_formed_choice`, `test_unknown_agent_rejected`, `test_missing_confidence_rejected`, `test_transient_error_retries_then_raises_apierror`, `test_key_never_in_exception_or_repr`. Mock the HTTP layer; assert the key value never appears in any error string.
- [ ] **Step 2: Run** `pytest tests/test_jev_labeler/test_client.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `_client.py`. Read key from `os.environ`; set auth header from it but never store it in a field that reprs. Parse per Jev's Choice schema (`choice`, `probabilities`, `confidence`). Retry transient failures with a short backoff.
- [ ] **Step 4: Run tests** — Expected: PASS.
- [ ] **Step 5: Commit** — `feat(jev): API client with typed-response parse`.

---

### Task 4: Metrics — routing-correctness, per-axis agreement, calibration

**Files:**
- Create: `spikes/jev_labeler/_metrics.py`
- Test: `tests/test_jev_labeler/test_metrics.py`

**Interfaces:**
- Consumes: `list[Row]` (gold) + aligned `list[Prediction|JevError]`.
- Produces:
  - `routing_correctness(rows, preds) -> float` — fraction where `pred.agent == row.gold_agent` over scored (non-error) rows.
  - `calibration_bins(rows, preds, *, bins:int=5) -> list[BinStat]` where `BinStat(lo:float, hi:float, n:int, accuracy:float)`; predictions with absent/out-of-range confidence are excluded and counted separately.
  - `summarize(rows, preds) -> dict` — RC, error count, excluded-confidence count, per-bin accuracy, and a `monotonic:bool` flag (no higher bin less accurate than a lower one).

- [ ] **Step 1: Write failing tests** — `test_rc_ignores_error_rows`, `test_calibration_bins_partition_confidence`, `test_out_of_range_confidence_excluded_and_counted`, `test_monotonic_flag_detects_inversion`.
- [ ] **Step 2: Run** `pytest tests/test_jev_labeler/test_metrics.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `_metrics.py` with pure functions over the gold/prediction lists.
- [ ] **Step 4: Run tests** — Expected: PASS.
- [ ] **Step 5: Commit** — `feat(jev): gold-agreement + calibration metrics`.

---

### Task 5: Pilot gate (Stage A0)

**Files:**
- Create: `spikes/jev_labeler/_pilot.py`
- Test: `tests/test_jev_labeler/test_pilot.py` (stubbed client — no network)

**Interfaces:**
- Consumes: `pilot_slice` (Task 1), `build_request` (Task 2), `JevClient` (Task 3).
- Produces:
  - `@dataclass PilotResult(n:int, round_tripped:int, schema_valid:int, errors:int, median_latency_ms:float, degenerate:bool, passed:bool, reasons:list[str])`
  - `run_pilot(rows:list[Row], client, criteria:dict[str,str], *, model:str) -> PilotResult` — runs the slice, applies the gate: all round-trip, outputs schema-valid, latency within envelope, not degenerate (not all one agent, confidence not constant).

- [ ] **Step 1: Write failing tests** — `test_pilot_passes_on_healthy_stub`, `test_pilot_fails_when_all_one_agent`, `test_pilot_fails_on_constant_confidence`, `test_pilot_fails_when_errors_present`.
- [ ] **Step 2: Run** `pytest tests/test_jev_labeler/test_pilot.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `_pilot.py`; `passed` is the AND of the gate conditions, with `reasons` listing any failure.
- [ ] **Step 4: Run tests** — Expected: PASS.
- [ ] **Step 5: Commit** — `feat(jev): pilot gate (stage A0)`.

---

### Task 6: Orchestrator + report + CLI

**Files:**
- Create: `spikes/jev_labeler/_eval.py`, `spikes/jev_labeler/__main__.py`
- Test: `tests/test_jev_labeler/test_eval.py` (stubbed client; tmp output path)

**Interfaces:**
- Consumes: all prior tasks.
- Produces:
  - `run_eval(contexts_path, gold_path, *, model:str, out_path:str, client=None, pilot_only:bool=False) -> int` — loads rows, builds criteria from the live catalog, runs the pilot gate; if it fails (or `pilot_only`), writes a pilot report and stops; else runs the full batch, computes metrics, writes the research report, returns an exit code.
  - CLI: `python -m spikes.jev_labeler --contexts <path> --gold <path> [--pilot-only] [--out docs/research/2026-12-06-jev-labeler-shadow-eval.md]`.

- [ ] **Step 1: Write failing tests** — `test_pilot_failure_stops_before_full_run`, `test_full_run_writes_report_with_rc_and_calibration`, `test_report_never_contains_key` (seed env key, assert absent from output file), `test_cli_pilot_only_flag`.
- [ ] **Step 2: Run** `pytest tests/test_jev_labeler/test_eval.py -v` — Expected: FAIL.
- [ ] **Step 3: Implement** `_eval.py` + `__main__.py`. Report includes: model id + run date, row counts (scored/error/join-miss), RC vs the GPT-labeler bar (0.7391), per-axis agreement, calibration table + `monotonic`, and the final GO/NO-GO read. Held-out set is the first corpus; the unioned 146-row set is added via its manifest join as a second pass.
- [ ] **Step 4: Run full suite** `./.venv/Scripts/python.exe -m pytest tests/test_jev_labeler/ -v` — Expected: PASS.
- [ ] **Step 5: Commit** — `feat(jev): eval orchestrator, report, CLI`.

---

## First real run (manual, after the suite is green)

Not a code task — the operator step that produces the verdict:

1. Export the key in the shell that runs step 2: `export JEV_API_KEY=...` (do not commit it; keep it out of shell history where practical).
2. Pilot: `python -m spikes.jev_labeler --contexts docs/research/2026-06-17-heldout-contexts.jsonl --gold docs/research/2026-06-17-heldout-gold.jsonl --pilot-only`. Inspect the pilot report; proceed only if `passed`.
3. Full run (drop `--pilot-only`); review RC vs 0.74, calibration monotonicity → record GO/NO-GO on #554.

## Self-review notes

- **Spec coverage:** pilot gate → Tasks 1,5; agreement-vs-gold → Task 4; calibration → Task 4; redaction/privacy → Tasks 1,2; no-runtime-change → package placement + Global Constraints; scope-to-judgments → Task 2 criteria filter; two gates → Tasks 5,6. All covered.
- **Review Focus:** all five lines have an owning task's test (Steps above).
- **Proportion:** plan carries interfaces/test-names, not bodies; shorter than implied code.
