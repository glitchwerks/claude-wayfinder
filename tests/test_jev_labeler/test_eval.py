"""Tests for the jev_labeler orchestrator, report and CLI (stubbed client only).

No test touches the network or a real ``JEV_API_KEY``: every run injects a
stub client and writes its report under ``tmp_path``.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from spikes.jev_labeler import __main__ as cli
from spikes.jev_labeler._client import (
    ApiError,
    JevError,
    MalformedResponse,
    MissingKeyError,
    Prediction,
)
from spikes.jev_labeler._corpus import RedactionError, load_rows
from spikes.jev_labeler._eval import (
    EXIT_OK,
    EXIT_PILOT_FAILED,
    _run_batch,
    run_eval,
)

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
        # Row 5 carries the sentinel in its content so row text is in play.
        suffix = f" {SENTINEL_KEY}" if i == 5 else ""
        ctx_lines.append(
            json.dumps(
                {
                    "corpus_id": i,
                    "input": {"task_description": f"Fix retry bug number {i}{suffix}"},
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
    assert _verdict(text).startswith("GO (provisional)")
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

    class LeakyErrors(StubClient):
        """Pilot succeeds; some full-run rows raise errors carrying the key."""

        def classify(self, body, valid_agents):
            if self.calls >= 20 and self.calls % 4 == 0:
                self.calls += 1
                raise ApiError(f"HTTP 500 key={SENTINEL_KEY}")
            return super().classify(body, valid_agents)

    class AlwaysLeaky(StubClient):
        def classify(self, body, valid_agents):
            self.calls += 1
            raise ApiError(f"HTTP 500 key={SENTINEL_KEY}")

    full_out = tmp_path / "full.md"
    pilot_out = tmp_path / "pilot.md"
    assert run_eval(contexts, gold, model="m", out_path=str(full_out),
                    client=LeakyErrors()) == EXIT_OK
    assert run_eval(contexts, gold, model="m", out_path=str(pilot_out),
                    client=AlwaysLeaky()) == EXIT_PILOT_FAILED

    written = [p for p in tmp_path.iterdir() if p.suffix == ".md"]
    assert {p.name for p in written} == {"full.md", "pilot.md"}
    # Sanity: the full run really did convert leaky errors into records.
    assert "error: 0" not in full_out.read_text(encoding="utf-8")
    for path in written:
        assert SENTINEL_KEY not in path.read_text(encoding="utf-8")


def _verdict(report: str) -> str:
    """Return the verdict line under the '## GO / NO-GO' heading."""
    return report.split("## GO / NO-GO\n\n")[1].splitlines()[0]


def _row_id(body: dict) -> int:
    return int(re.search(r"number (\d+)", body["state"]).group(1))


class ParityClient(StubClient):
    """Answers by gold parity: correct when ``wrong`` is False, else flipped."""

    def __init__(self, *, wrong: bool) -> None:
        super().__init__()
        self.wrong = wrong

    def classify(self, body, valid_agents):
        self.calls += 1
        even = _row_id(body) % 2 == 0
        if self.wrong:
            even = not even
        return Prediction(
            agent="code-writer" if even else "debugger",
            confidence=0.2 + 0.05 * (self.calls % 15),
            probabilities={a: 0.5 for a in CATALOG_AGENTS},
            raw={},
        )


def test_verdict_switches_between_go_and_no_go(corpus, tmp_path):
    contexts, gold = corpus
    good, bad = tmp_path / "good.md", tmp_path / "bad.md"

    run_eval(contexts, gold, model="m", out_path=str(good),
             client=ParityClient(wrong=False))
    run_eval(contexts, gold, model="m", out_path=str(bad),
             client=ParityClient(wrong=True))

    assert _verdict(good.read_text(encoding="utf-8")).startswith("GO (provisional)")
    assert _verdict(bad.read_text(encoding="utf-8")).startswith(
        "NO-GO: RC (routable-scoped rows) 0.0000 < 0.7391"
    )


def test_run_batch_converts_errors_in_row_order(corpus):
    contexts, gold = corpus
    rows, _ = load_rows(contexts, gold)
    failing = {2: ApiError("HTTP 500"), 4: MalformedResponse("missing 'choice'")}

    class Flaky(StubClient):
        def classify(self, body, valid_agents):
            exc = failing.get(_row_id(body))
            if exc is not None:
                raise exc
            return super().classify(body, valid_agents)

    results = _run_batch(rows, Flaky(), dict(CATALOG_AGENTS), "m")

    assert len(results) == len(rows)
    for row, res in zip(rows, results):
        if row.corpus_id in failing:
            assert isinstance(res, JevError)
            assert res.corpus_id == row.corpus_id
            assert res.kind == type(failing[row.corpus_id]).__name__
        else:
            assert isinstance(res, Prediction)
    assert [r.kind for r in results if isinstance(r, JevError)] == [
        "ApiError",
        "MalformedResponse",
    ]


def test_missing_key_propagates_when_client_is_none(corpus, tmp_path, monkeypatch):
    contexts, gold = corpus
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    out = tmp_path / "report.md"

    with pytest.raises(MissingKeyError):
        run_eval(contexts, gold, model="m", out_path=str(out), client=None)
    assert not out.exists()


def test_redaction_error_propagates(corpus, tmp_path):
    contexts, gold = corpus
    text = Path(contexts).read_text(encoding="utf-8")
    Path(contexts).write_text(
        text.replace("bug number 7", "bug number 7 mail bob@example.com"),
        encoding="utf-8",
    )
    stub = StubClient()
    out = tmp_path / "report.md"

    with pytest.raises(RedactionError):
        run_eval(contexts, gold, model="m", out_path=str(out), client=stub)
    assert not out.exists()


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
    assert args.out is None  # unset -> per-report defaults apply
    assert cli.DEFAULT_OUT == "docs/research/2026-12-06-jev-labeler-shadow-eval.md"
    assert cli.DEFAULT_PILOT_OUT == (
        "docs/research/2026-12-06-jev-labeler-shadow-eval-pilot.md"
    )
    assert cli.DEFAULT_PILOT_OUT != cli.DEFAULT_OUT
    assert args.pilot_only is False


def test_cli_pilot_only_does_not_write_full_report_default(corpus, tmp_path, monkeypatch):
    contexts, gold = corpus
    monkeypatch.chdir(tmp_path)
    cli.main(["--contexts", contexts, "--gold", gold, "--pilot-only"],
             client=StubClient())
    assert not (tmp_path / cli.DEFAULT_OUT).exists()
    assert (tmp_path / cli.DEFAULT_PILOT_OUT).exists()


def test_cli_pilot_failure_in_full_run_does_not_clobber_full_report(
    corpus, tmp_path, monkeypatch
):
    contexts, gold = corpus
    monkeypatch.chdir(tmp_path)
    full = tmp_path / cli.DEFAULT_OUT
    full.parent.mkdir(parents=True)
    full.write_text("COMMITTED FULL REPORT", encoding="utf-8")
    code = cli.main(["--contexts", contexts, "--gold", gold],
                    client=StubClient(fail=True))
    assert code == EXIT_PILOT_FAILED
    assert full.read_text(encoding="utf-8") == "COMMITTED FULL REPORT"
    assert (tmp_path / cli.DEFAULT_PILOT_OUT).exists()


def test_cli_explicit_out_honored_for_pilot_and_full(corpus, tmp_path):
    contexts, gold = corpus
    a, b = tmp_path / "a.md", tmp_path / "b.md"
    cli.main(["--contexts", contexts, "--gold", gold, "--pilot-only",
              "--out", str(a)], client=StubClient())
    cli.main(["--contexts", contexts, "--gold", gold, "--out", str(b)],
             client=StubClient())
    assert "pilot" in a.read_text(encoding="utf-8").lower()
    assert "held-out" in b.read_text(encoding="utf-8")


class _FailAfterPilot(StubClient):
    """Rows with ids in ``bad`` raise ``exc_factory()`` once past the pilot."""

    def __init__(self, exc_factory, bad):
        super().__init__()
        self.exc_factory = exc_factory
        self.bad = bad

    def classify(self, body, valid_agents):
        if _row_id(body) in self.bad:
            self.calls += 1
            raise self.exc_factory()
        return super().classify(body, valid_agents)


@pytest.mark.parametrize(
    "factory,kind",
    [(lambda: RecursionError("deep"), "RecursionError"),
     (lambda: OSError(f"ssl {SENTINEL_KEY}"), "OSError"),
     (lambda: KeyError(SENTINEL_KEY), "KeyError")],
)
def test_run_batch_isolates_unexpected_exceptions_per_row(corpus, factory, kind):
    contexts, gold = corpus
    rows, _ = load_rows(contexts, gold)
    client = _FailAfterPilot(factory, bad={3})
    results = _run_batch(rows, client, dict(CATALOG_AGENTS), "m")
    assert len(results) == len(rows)
    errs = [r for r in results if isinstance(r, JevError)]
    assert [(e.corpus_id, e.kind) for e in errs] == [(3, kind)]
    assert SENTINEL_KEY not in errs[0].detail
    assert sum(isinstance(r, Prediction) for r in results) == len(rows) - 1


def test_run_batch_still_propagates_missing_key_and_redaction(corpus):
    contexts, gold = corpus
    rows, _ = load_rows(contexts, gold)
    for exc in (MissingKeyError("JEV_API_KEY is not set"), RedactionError("pii")):

        class Boom(StubClient):
            def classify(self, body, valid_agents, _e=exc):
                raise _e

        with pytest.raises(type(exc)):
            _run_batch(rows, Boom(), dict(CATALOG_AGENTS), "m")


def _verdict_for(overrides):
    from spikes.jev_labeler._eval import _full_report

    base = {
        "routing_correctness": 0.9, "rc_scored": 0.9, "rc_all": 0.9,
        "scored": 146, "errors": 0, "joined": 146, "coverage": 1.0,
        "excluded_confidence": 0, "bins": [], "bin_accuracy": [],
        "monotonic": True, "nonempty_bins": 3,
    }
    base.update(overrides)
    return _verdict(_full_report("m", base, 146, 0))


def test_verdict_no_go_on_insufficient_coverage_even_if_rc_scored_perfect():
    v = _verdict_for({"rc_scored": 1.0, "rc_all": 0.04, "scored": 6,
                      "errors": 140, "coverage": 6 / 146})
    assert v.startswith("NO-GO")
    assert "insufficient coverage: 6/146 rows scored" in v


def test_verdict_no_go_on_coverage_even_when_rc_all_would_pass():
    v = _verdict_for({"scored": 100, "errors": 46, "coverage": 100 / 146})
    assert v.startswith("NO-GO")
    assert "insufficient coverage: 100/146" in v


def test_verdict_uses_rc_all_not_rc_scored_against_bar():
    v = _verdict_for({"rc_scored": 0.95, "rc_all": 0.70, "scored": 140,
                      "errors": 6, "coverage": 140 / 146})
    assert v.startswith("NO-GO")
    assert "RC (routable-scoped rows) 0.7000 < 0.7391" in v


def test_verdict_refuses_go_without_calibration_signal():
    v = _verdict_for({"nonempty_bins": 1})
    assert v.startswith("NO-GO")
    assert "no signal" in v


def test_go_verdict_names_unchecked_conditions():
    v = _verdict_for({})
    assert v.startswith("GO (provisional)")
    for phrase in ("per-axis", "decision class", "cost", "latency", "kernel"):
        assert phrase in v


def test_report_shows_both_rc_figures():
    from spikes.jev_labeler._eval import _full_report

    m = {"routing_correctness": 0.8, "rc_scored": 0.8, "rc_all": 0.7,
         "scored": 10, "errors": 2, "joined": 12, "coverage": 10 / 12,
         "excluded_confidence": 0, "bins": [], "bin_accuracy": [],
         "monotonic": True, "nonempty_bins": 3}
    text = _full_report("m", m, 12, 0)
    assert "RC (scored rows only): 0.8000" in text
    assert "RC (routable-scoped joined rows" in text and "0.7000" in text


# --- PR #558 review: routable-scoped denominator + candidate-pool parity -----

NON_ROUTABLE_GOLD = ["self_handle", "self_handle_unaided", "mixed_content",
                     "needs_more_detail"]


def _mixed_corpus(tmp_path, monkeypatch, n_routable=30, n_non=4):
    """Routable rows 0..n-1 plus non-routable gold rows with ids 100+."""
    catalog = tmp_path / "catalog.json"
    catalog.write_text(
        json.dumps({"entries": [
            {"name": n, "kind": "agent", "description": d}
            for n, d in CATALOG_AGENTS.items()
        ]}),
        encoding="utf-8",
    )
    monkeypatch.setenv("DISPATCH_CATALOG_PATH", str(catalog))
    ids = list(range(n_routable)) + [100 + i for i in range(n_non)]
    ctx, gold = [], []
    for i in ids:
        ga = ("code-writer" if i % 2 == 0 else "debugger") if i < 100 else (
            NON_ROUTABLE_GOLD[(i - 100) % 4])
        ctx.append(json.dumps({"corpus_id": i, "input": {
            "task_description": f"Fix retry bug number {i}"}}))
        gold.append(json.dumps({
            "corpus_id": i, "gold_agent": ga, "domain": "code",
            "posture": "build", "is_any": False, "confidence": "high",
            "disputed": False}))
    c, g = tmp_path / "ctx.jsonl", tmp_path / "gold.jsonl"
    c.write_text("\n".join(ctx), encoding="utf-8")
    g.write_text("\n".join(gold), encoding="utf-8")
    return str(c), str(g)


def test_non_routable_gold_rows_excluded_from_scope_and_denominator(
    tmp_path, monkeypatch
):
    contexts, gold = _mixed_corpus(tmp_path, monkeypatch)
    seen: list[int] = []

    class Recording(ParityClient):
        def classify(self, body, valid_agents):
            seen.append(_row_id(body))
            return super().classify(body, valid_agents)

    out = tmp_path / "report.md"
    code = run_eval(contexts, gold, model="m", out_path=str(out),
                    client=Recording(wrong=False))

    assert code == EXIT_OK
    assert len(seen) == 20 + 30  # pilot + 30 routable rows, never the 4 others
    assert all(i < 100 for i in seen)  # pilot slice is scoped too
    text = out.read_text(encoding="utf-8")
    assert "Coverage: 30/30 rows scored" in text
    assert "scored 30 of 30 routable rows" in text
    assert "4 non-routable gold rows excluded" in text
    assert "RC (routable-scoped joined rows, errors count as misses): 1.0000" in text


def test_scope_routable_uses_build_agent_criteria_constant():
    from spikes.jev_labeler import _request
    from spikes.jev_labeler._eval import scope_routable

    class R:
        def __init__(self, g):
            self.gold_agent = g

    rows = [R("code-writer"), *(R(g) for g in sorted(_request.NON_DELEGATABLE))]
    assert [r.gold_agent for r in scope_routable(rows)] == ["code-writer"]


def test_catalog_excludes_non_routable_and_dormant_plugin_agents(
    tmp_path, monkeypatch
):
    from spikes.jev_labeler._eval import load_catalog_agents

    catalog = tmp_path / "catalog.json"
    catalog.write_text(json.dumps({"entries": [
        {"name": "code-writer", "kind": "agent", "source": "owned",
         "routable": True, "description": "Writes code."},
        {"name": "general-purpose", "kind": "agent", "source": "owned",
         "routable": False, "description": "The router."},
        {"name": "dormant", "kind": "agent", "source": "plugin",
         "routable": True, "description": "Dormant plugin agent."},
        {"name": "Explore", "kind": "agent", "source": "builtin",
         "description": "Builtin."},
        {"name": "python", "kind": "skill", "source": "owned",
         "description": "skill"},
    ]}), encoding="utf-8")
    monkeypatch.setenv("DISPATCH_CATALOG_PATH", str(catalog))

    assert set(load_catalog_agents()) == {"code-writer", "Explore"}
