"""Tests for the jev_labeler orchestrator, report and CLI (stubbed client only).

No test touches the network or a real ``JEV_API_KEY``: every run injects a
stub client and writes its report under ``tmp_path``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spikes.jev_labeler import __main__ as cli
from spikes.jev_labeler._client import ApiError, Prediction
from spikes.jev_labeler._eval import EXIT_OK, EXIT_PILOT_FAILED, run_eval

CATALOG_AGENTS = {"code-writer": "Writes code.", "debugger": "Fixes bugs."}
N_ROWS = 30
SENTINEL_KEY = "SENTINEL-KEY-do-not-leak-0123456789"


@pytest.fixture
def corpus(tmp_path, monkeypatch):
    """Write a tiny catalog + contexts/gold JSONL; return (contexts, gold)."""
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps(
            {
                "entries": [
                    {"name": n, "kind": "agent", "description": d}
                    for n, d in CATALOG_AGENTS.items()
                ]
                + [{"name": "python", "kind": "skill", "description": "skill"}]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("DISPATCH_CATALOG_PATH", str(catalog))

    contexts = tmp_path / "contexts.jsonl"
    gold = tmp_path / "gold.jsonl"
    ctx_lines, gold_lines = [], []
    for i in range(N_ROWS):
        ctx_lines.append(
            json.dumps(
                {
                    "corpus_id": i,
                    "input": {"task_description": f"Fix retry bug number {i}"},
                }
            )
        )
        gold_lines.append(
            json.dumps(
                {
                    "corpus_id": i,
                    "gold_agent": "code-writer" if i % 2 == 0 else "debugger",
                    "domain": "code",
                    "posture": "build",
                    "is_any": False,
                    "confidence": "high",
                    "disputed": False,
                }
            )
        )
    # One context with no gold row -> join-miss.
    ctx_lines.append(
        json.dumps({"corpus_id": 999, "input": {"task_description": "orphan"}})
    )
    contexts.write_text("\n".join(ctx_lines), encoding="utf-8")
    gold.write_text("\n".join(gold_lines), encoding="utf-8")
    return str(contexts), str(gold)


class StubClient:
    """Records calls; alternates agents with varying confidence, or fails."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self.fail = fail

    def classify(self, body: dict, valid_agents) -> Prediction:
        self.calls += 1
        if self.fail:
            raise ApiError("HTTP 500")
        agent = "code-writer" if self.calls % 2 else "debugger"
        conf = 0.2 + 0.05 * (self.calls % 15)
        return Prediction(
            agent=agent,
            confidence=conf,
            probabilities={a: 0.5 for a in CATALOG_AGENTS},
            raw={},
        )


def test_pilot_failure_stops_before_full_run(corpus, tmp_path):
    contexts, gold = corpus
    stub = StubClient(fail=True)
    out = tmp_path / "report.md"

    code = run_eval(contexts, gold, model="m", out_path=str(out), client=stub)

    assert code == EXIT_PILOT_FAILED
    assert stub.calls == 20  # pilot slice only, never the 30-row batch
    text = out.read_text(encoding="utf-8")
    assert "Pilot" in text and "FAILED" in text


def test_full_run_writes_report_with_rc_and_calibration(corpus, tmp_path):
    contexts, gold = corpus
    stub = StubClient()
    out = tmp_path / "report.md"

    code = run_eval(contexts, gold, model="jev-test", out_path=str(out), client=stub)

    assert code == EXIT_OK
    assert stub.calls == 20 + N_ROWS  # pilot, then the full batch
    text = out.read_text(encoding="utf-8")
    assert "jev-test" in text
    assert "0.7391" in text  # GPT-labeler bar shown alongside RC
    assert "Routing correctness" in text
    assert "monotonic" in text.lower()
    assert "Calibration" in text
    assert "deferred (agent->axis mapping not wired in Phase A)" in text
    assert "join-miss: 1" in text
    assert "scored: 30" in text
    assert "GO" in text
    assert "146-row" in text


def test_full_run_converts_call_errors_to_aligned_records(corpus, tmp_path):
    contexts, gold = corpus

    class FlakyAfterPilot(StubClient):
        def classify(self, body, valid_agents):
            # Pilot consumes the first 20 calls; fail every 3rd full-run call.
            if self.calls >= 20 and (self.calls - 20) % 3 == 0:
                self.calls += 1
                raise ApiError("HTTP 500")
            return super().classify(body, valid_agents)

    out = tmp_path / "report.md"
    code = run_eval(
        contexts, gold, model="m", out_path=str(out), client=FlakyAfterPilot()
    )

    assert code == EXIT_OK
    text = out.read_text(encoding="utf-8")
    assert "error: 10" in text
    assert "scored: 20" in text


def test_report_never_contains_key(corpus, tmp_path, monkeypatch):
    contexts, gold = corpus
    monkeypatch.setenv("JEV_API_KEY", SENTINEL_KEY)
    out = tmp_path / "report.md"

    run_eval(contexts, gold, model="m", out_path=str(out), client=StubClient())
    pilot_out = tmp_path / "pilot.md"
    run_eval(
        contexts,
        gold,
        model="m",
        out_path=str(pilot_out),
        client=StubClient(fail=True),
    )

    for path in (out, pilot_out):
        assert SENTINEL_KEY not in path.read_text(encoding="utf-8")


def test_cli_pilot_only_flag(corpus, tmp_path):
    contexts, gold = corpus
    stub = StubClient()
    out = tmp_path / "pilot-only.md"

    code = cli.main(
        [
            "--contexts",
            contexts,
            "--gold",
            gold,
            "--pilot-only",
            "--out",
            str(out),
            "--model",
            "m",
        ],
        client=stub,
    )

    assert code == EXIT_OK
    assert stub.calls == 20  # pilot only, full batch skipped
    assert "pilot-only" in out.read_text(encoding="utf-8").lower()


def test_cli_default_out_path_is_research_report():
    args = cli.build_parser().parse_args(["--contexts", "c", "--gold", "g"])
    assert args.out == "docs/research/2026-12-06-jev-labeler-shadow-eval.md"
    assert args.pilot_only is False
    assert isinstance(Path(args.out), Path)
