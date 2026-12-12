"""Tests for the jev_labeler pilot gate (Stage A0), using a stubbed client."""

from __future__ import annotations

import time

from spikes.jev_labeler._client import ApiError, MalformedResponse, Prediction
from spikes.jev_labeler._corpus import Row
from spikes.jev_labeler._pilot import PilotResult, run_pilot

CRITERIA = {"code-writer": "Writes code.", "debugger": "Fixes bugs."}


def _row(i: int) -> Row:
    return Row(
        corpus_id=i,
        task_description=f"Fix the flaky retry logic in worker {i}",
        file_paths=["src/sync/worker.py"],
        agent_mentions=[],
        tool_mentions=["Bash"],
        command_prefix=None,
        gold_agent="code-writer",
        domain="backend",
        posture="build",
        is_any=False,
        confidence="high",
        disputed=False,
    )


def _pred(agent: str, confidence: float) -> Prediction:
    return Prediction(
        agent=agent,
        confidence=confidence,
        probabilities={a: 0.5 for a in CRITERIA},
        raw={},
    )


class StubClient:
    """Returns canned outcomes in order; an Exception instance is raised."""

    def __init__(self, outcomes: list, delay_s: float = 0.0) -> None:
        self._outcomes = list(outcomes)
        self._delay_s = delay_s
        self.calls = 0

    def classify(self, body: dict, valid_agents) -> Prediction:
        self.calls += 1
        if self._delay_s:
            time.sleep(self._delay_s)
        outcome = self._outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


def _run(outcomes: list, n: int = 4, **kw) -> PilotResult:
    rows = [_row(i) for i in range(n)]
    return run_pilot(rows, StubClient(outcomes), CRITERIA, model="m", **kw)


def test_pilot_passes_on_healthy_stub():
    res = _run(
        [
            _pred("code-writer", 0.9),
            _pred("debugger", 0.7),
            _pred("code-writer", 0.8),
            _pred("debugger", 0.6),
        ]
    )
    assert res.passed is True
    assert res.reasons == []
    assert (res.n, res.round_tripped, res.schema_valid, res.errors) == (4, 4, 4, 0)
    assert res.degenerate is False


def test_pilot_fails_when_all_one_agent():
    res = _run([_pred("code-writer", c) for c in (0.9, 0.8, 0.7, 0.6)])
    assert res.passed is False
    assert res.degenerate is True
    assert "degenerate: fewer than 2 distinct predicted agents" in res.reasons


def test_pilot_fails_on_constant_confidence():
    res = _run(
        [
            _pred("code-writer", 0.5),
            _pred("debugger", 0.5),
            _pred("code-writer", 0.5),
            _pred("debugger", 0.5),
        ]
    )
    assert res.passed is False
    assert res.degenerate is True
    assert "degenerate: confidence is constant" in res.reasons


def test_pilot_fails_when_errors_present():
    res = _run(
        [
            _pred("code-writer", 0.9),
            ApiError("HTTP 500"),
            _pred("debugger", 0.7),
            MalformedResponse("missing 'choice'"),
        ]
    )
    assert res.passed is False
    assert res.errors == 2
    assert res.round_tripped == 2
    assert "errors: 2 call(s) failed" in res.reasons
    assert "round-trip: 2/4 succeeded" in res.reasons
    # The slice is not aborted by a failure: every row was attempted.


def test_pilot_fails_when_latency_over_envelope():
    rows = [_row(i) for i in range(2)]
    client = StubClient([_pred("code-writer", 0.9), _pred("debugger", 0.6)], 0.01)
    res = run_pilot(rows, client, CRITERIA, model="m", max_median_latency_ms=1.0)
    assert res.passed is False
    assert res.median_latency_ms > 1.0
    assert any(r.startswith("latency: median") for r in res.reasons)


def test_pilot_all_errors_reports_zero_latency_and_degenerate():
    res = _run([ApiError("HTTP 500")] * 4)
    assert res.median_latency_ms == 0.0
    assert res.degenerate is True
    assert res.passed is False
