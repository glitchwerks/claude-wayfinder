---
title: "Jev-as-Labeler Shadow Evaluation — Phase A Design"
date: 2026-12-06
issue: glitchwerks/claude-wayfinder#554
milestone: "Calibrated labeler evaluation (Jev / System One)"
status: APPROVED — 2026-12-06
---

# Jev-as-Labeler Shadow Evaluation — Phase A Design

## Intent & why

Evaluate whether TypeSafe **Jev** — a hosted, calibrated, zero-shot "System One"
classifier (typed `choice` + `probabilities` + `confidence`, ~$0.00008/call,
70–500 ms, no string generation) — can replace or augment the authoring-time
**Phase 0b GPT labeler** that builds `claude-wayfinder`'s gold corpus.

The motivation is maintenance cost: the corpus-labeling and threshold-tuning
machinery is the source of most of the open backlog (#547, #474, #432). A
calibrated labeler that matches or beats the GPT labeler against human gold
would let that burden shrink, **without changing the shipped router**.

The shipped router stays the deterministic lexical kernel (v2.0.0, #545). This
is an *authoring-time* evaluation only — see Non-goals.

## Goals

- **Pilot gate first.** Before any full-corpus run, validate the mechanism on a
  ~20-row smoke slice (see A0 below). The full evaluation is gated on the pilot
  passing.
- Measure Jev's agreement with **human gold labels** on the existing corpus.
- Measure whether Jev's **confidence is calibrated** (higher confidence ⇒ higher accuracy).
- Benchmark both against the incumbent **Phase 0b GPT labeler** (RC 0.7391 / CW
  0.2031; per-axis domain 69.6%, posture 84.1%, held-out #387) and against the
  deterministic kernel's routing-correctness.
- Produce a dated research report with an explicit GO/NO-GO verdict.

## Non-goals (Phase A)

- **No runtime change.** The kernel is untouched; nothing calls Jev at routing time.
- No hook/shadow-mode pipeline wiring.
- No committed Jev-generated gold labels.
- No Phase B runtime tiebreaker (deferred; see Forward hooks).

## Anti-goals (would make this a failure even if it "works")

- Sending **un-redacted** real session contexts to a third-party hosted API.
  Only the committed *redacted* corpus may leave the machine.
- Optimizing for **agreement with the kernel** instead of correctness against
  human gold. The kernel is a baseline to beat, not an oracle.
- Treating vendor claims ("can't hallucinate", "guaranteed schema") as measured
  facts. We measure.

## Constraints

- **Stay local at runtime** — this phase never touches the routing path.
- **Privacy** — redacted corpus only; pay-as-you-go has no zero-data-retention
  (Custom tier only).
- **Reproducibility caveat** — Jev is non-deterministic ("similar answers for
  similar inputs") and `jev-latest` can drift. Pin the model id in the report and
  record run date; treat results as a dated snapshot, not a replayable artifact.
- **Early access** — requires a Jev API key (waitlist).

## Approaches considered

- **A1 — Offline batch script over committed redacted gold (CHOSEN).**
  A standalone harness reads the redacted gold jsonl, builds a Jev request per
  row (`state` = composed dispatch context; `questions` = scoped routing
  choice), calls the API, and writes labels + confidence. A second pass computes
  agreement-vs-gold and calibration, emits a report. Reuses the
  `spikes/domain_encoder/_eval.py` metrics scaffolding pattern. Simplest thing
  that answers the question; matches "shadow-first" and "stay local"; zero
  runtime risk.

- **A2 — Wire Jev into the existing shadow-mode hook path (REJECTED for Phase A).**
  Capture Jev decisions live alongside kernel decisions in production sessions.
  Rejected: that path *is* runtime, contradicts "stay local", and is scope the
  question does not need. It is the natural shape for Phase B, not A.

- **A3 — Bespoke new eval framework (REJECTED).**
  Rejected as over-engineering; A1 reuses the proven `domain_encoder` /
  held-out-validation RC/CW method instead of inventing metrics.

## The how (decided)

### Stage A0 — pilot gate (runs first)

A ~20-row smoke slice, sampled to span the decision classes (and ideally the
GPT labeler's known weak spots — `build` posture, `research`). Purpose is
mechanism validation, **not** a verdict on Jev's quality:

- Confirms the API key works and requests/responses round-trip.
- Confirms the `state`/`criteria` mapping yields well-formed typed outputs
  (valid agent choices, confidence present).
- Confirms per-call cost/latency matches the vendor's stated envelope.
- Surfaces any gross systematic failure before spending the full corpus.

**Pilot gate (pass to proceed to the full run):** requests round-trip, outputs
are schema-valid agent choices, cost/latency within the stated envelope, and no
obvious degenerate pattern (e.g. everything returns one agent, or confidence is
constant). A pilot failure stops Phase A here and sends us back to the mapping
or the premise — it does **not** roll on to the full corpus.

### Full evaluation (only after the pilot gate passes)

- **Task shape sent to Jev:** scoped to **agent selection** (Choice over the
  catalog's agent set), optionally plus a **`delegate` vs `self_handle`** Noul.
  Excluded by construction: `needs_more_detail` (feature-density gate) and
  `mixed_content` (path-disjointness) — structural computations, not judgments.
- **Inputs:** `state` = the row's composed dispatch context (redacted);
  `criteria` map = catalog agent `description:` fields (already prose, ~1:1 with
  Jev's Choice input).
- **Metrics:** primary = routing-correctness vs human gold (RC) and per-axis
  agreement; secondary = calibration (accuracy binned by returned confidence).
  Report in-sample and held-out **separately**; flag the in-sample tuning bias.
- **Baselines:** Phase 0b GPT labeler (incumbent) and the deterministic kernel.
- **Output:** `docs/research/2026-12-06-jev-labeler-shadow-eval.md` + harness
  script. Model id and run date pinned in the report.

## Kill criteria

There are **two** gates. The **pilot gate** (mechanism-validity, see A0 above)
must pass before the full run. The **final GO/NO-GO** below (Jev-quality) is
fixed before the full run and decides whether Jev-as-labeler is worth pursuing.

### Final GO/NO-GO (fixed before the full run)

- **GO** (pursue Jev-as-labeler): Jev gold-agreement **≥** GPT labeler
  (RC ≥ ~0.74; per-axis ≥ 69.6% domain / 84.1% posture) **AND** calibration
  monotonic (no higher-confidence bin less accurate than a lower one) **AND**
  cost/latency within budget.
- **NO-GO:** Jev **<** GPT labeler on gold agreement, **OR** calibration flat or
  inverted, **OR** systematic failure of a decision class.

## Forward hooks for Phase B (later, not built now)

Factor the Jev adapter — `state`/`questions` builder + typed-response parser —
as a reusable module (outside the runtime package) so a future Phase B runtime
tiebreaker (kernel decides; Jev only on low-confidence rows; **local kernel
fallback if the API is unavailable**, behind a feature flag) can reuse it
without rework.

## Left to the builder

- Exact harness module layout and CLI (follow the `domain_encoder` spike shape).
- Confidence-bin boundaries for the calibration curve.
- Request batching / rate-limit handling against the Jev API.
- Which gold jsonl(s) are the canonical inputs (the unioned set + held-out).
