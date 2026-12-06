"""Eval orchestrator: pilot gate, full batch, research report.

Exit codes returned by :func:`run_eval`:

* ``EXIT_OK`` (0): pilot-only run whose pilot passed, or a full run that
  completed (the GO/NO-GO verdict lives in the report, not the exit code).
* ``EXIT_PILOT_FAILED`` (1): the pilot gate failed; no full batch was run.

``MissingKeyError`` and ``RedactionError`` are deliberately not caught: they
abort the run loudly rather than send unredacted data or fake a key.
"""

from __future__ import annotations

import datetime
import json
import os
from pathlib import Path

from ._client import ApiError, JevClient, JevError, MalformedResponse, Prediction
from ._corpus import load_rows, pilot_slice
from ._metrics import summarize
from ._pilot import PilotResult, run_pilot
from ._request import build_agent_criteria, build_request

EXIT_OK = 0
EXIT_PILOT_FAILED = 1

# GPT-labeler routing-correctness bar the Jev labeler must meet.
GPT_LABELER_BAR = 0.7391
# Per-axis GO bars (design); reported as pending until an agent->axis mapping
# is wired in.
DOMAIN_BAR = 0.696
POSTURE_BAR = 0.841

_CALL_ERRORS = (ApiError, MalformedResponse)


def _catalog_path() -> Path:
    """Resolve the dispatch catalog (env override, then canonical default)."""
    env = os.environ.get("DISPATCH_CATALOG_PATH")
    if env:
        return Path(env)
    base = Path(os.environ.get("CLAUDE_HOME") or Path.home() / ".claude")
    return base / "state" / "dispatch-catalog.json"


def load_catalog_agents() -> dict[str, str]:
    """Return ``{agent_name: description}`` from the live dispatch catalog."""
    data = json.loads(_catalog_path().read_text(encoding="utf-8"))
    return {
        e["name"]: (e.get("description") or "").strip()
        for e in data.get("entries", [])
        if e.get("kind") == "agent" and e.get("name")
    }


def _run_batch(rows, client, criteria, model) -> list[Prediction | JevError]:
    """Classify every row, keeping the result list 1:1 aligned with ``rows``.

    A raised ``ApiError`` / ``MalformedResponse`` becomes a ``JevError`` record
    (class name + the client's already-sanitised message; never a body or key).
    """
    valid_agents = set(criteria)
    results: list[Prediction | JevError] = []
    for row in rows:
        body = build_request(row, criteria, model=model)
        try:
            results.append(client.classify(body, valid_agents))
        except _CALL_ERRORS as exc:
            results.append(
                JevError(
                    corpus_id=row.corpus_id, kind=type(exc).__name__, detail=str(exc)
                )
            )
    return results


def _header(model: str, title: str) -> list[str]:
    return [
        f"# {title}",
        "",
        f"- Model: `{model}`",
        f"- Run date: {datetime.date.today().isoformat()}",
    ]


def _pilot_report(
    model: str, pilot: PilotResult, *, pilot_only: bool, n_rows: int, join_miss: int
) -> str:
    verdict = "PASSED" if pilot.passed else "FAILED"
    lines = _header(model, "Jev labeler shadow-eval: pilot report")
    lines += [
        f"- Mode: {'pilot-only' if pilot_only else 'full run (stopped at pilot)'}",
        f"- Corpus rows: {n_rows} (join-miss: {join_miss})",
        "",
        f"## Pilot gate (stage A0): {verdict}",
        "",
        f"- n: {pilot.n}",
        f"- round-tripped: {pilot.round_tripped}",
        f"- schema-valid: {pilot.schema_valid}",
        f"- errors: {pilot.errors}",
        f"- median latency: {pilot.median_latency_ms:.1f} ms",
        f"- degenerate: {pilot.degenerate}",
    ]
    if pilot.reasons:
        lines += ["", "Reasons:"] + [f"- {r}" for r in pilot.reasons]
    lines += [
        "",
        "A pilot pass validates the request/response mechanism only; it is not"
        " the accuracy GO/NO-GO gate.",
    ]
    return "\n".join(lines) + "\n"


def _full_report(model: str, metrics: dict, n_rows: int, join_miss: int) -> str:
    rc = metrics["routing_correctness"]
    monotonic = metrics["monotonic"]
    rc_ok = rc >= GPT_LABELER_BAR
    if rc_ok and monotonic:
        verdict = (
            "GO (provisional): RC meets the bar and calibration is monotonic;"
            " per-axis agreement is pending (not wired in Phase A)."
        )
    else:
        failed = [
            msg
            for ok, msg in (
                (rc_ok, f"RC {rc:.4f} < {GPT_LABELER_BAR}"),
                (monotonic, "calibration is not monotonic"),
            )
            if not ok
        ]
        verdict = "NO-GO: " + "; ".join(failed) + "."
    lines = _header(model, "Jev labeler shadow-eval: held-out report")
    lines += [
        "",
        "## Row counts",
        "",
        f"- corpus rows: {n_rows}",
        f"- scored: {metrics['scored']}",
        f"- error: {metrics['errors']}",
        f"- join-miss: {join_miss}",
        f"- excluded from calibration (unusable confidence): "
        f"{metrics['excluded_confidence']}",
        "",
        "## Routing correctness",
        "",
        f"- Routing correctness (Jev): {rc:.4f}",
        f"- GPT-labeler bar: {GPT_LABELER_BAR}",
        "",
        "## Per-axis agreement",
        "",
        "- domain: deferred (agent->axis mapping not wired in Phase A)"
        f" (bar {DOMAIN_BAR:.1%})",
        "- posture: deferred (agent->axis mapping not wired in Phase A)"
        f" (bar {POSTURE_BAR:.1%})",
        "",
        "## Calibration",
        "",
        "| bin | n | accuracy |",
        "|---|---|---|",
    ]
    for b in metrics["bins"]:
        acc = f"{b.accuracy:.3f}" if b.n else "n/a"
        lines.append(f"| [{b.lo:.1f}, {b.hi:.1f}) | {b.n} | {acc} |")
    lines += [
        "",
        f"Confidence monotonic: {monotonic}",
        "",
        "## GO / NO-GO",
        "",
        verdict,
        "",
        "## Deferred",
        "",
        "- The unioned 146-row set (manifest join) is a documented second pass,"
        " not covered here.",
    ]
    return "\n".join(lines) + "\n"


def _write(out_path: str, text: str) -> None:
    path = Path(out_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def run_eval(
    contexts_path: str,
    gold_path: str,
    *,
    model: str,
    out_path: str,
    client=None,
    pilot_only: bool = False,
) -> int:
    """Run the pilot gate and (if it passes) the full held-out batch.

    ``client=None`` lazily constructs a real :class:`JevClient` (reads
    ``JEV_API_KEY``); tests always inject a stub.

    Returns:
        ``EXIT_OK`` if the pilot passed (and the full run completed unless
        ``pilot_only``), else ``EXIT_PILOT_FAILED``.
    """
    rows, unmatched = load_rows(contexts_path, gold_path)
    criteria = build_agent_criteria(load_catalog_agents())
    if client is None:
        client = JevClient(model=model)

    pilot = run_pilot(pilot_slice(rows), client, criteria, model=model)
    if pilot_only or not pilot.passed:
        _write(
            out_path,
            _pilot_report(
                model,
                pilot,
                pilot_only=pilot_only,
                n_rows=len(rows),
                join_miss=len(unmatched),
            ),
        )
        return EXIT_OK if pilot.passed else EXIT_PILOT_FAILED

    preds = _run_batch(rows, client, criteria, model)
    metrics = summarize(rows, preds)
    _write(out_path, _full_report(model, metrics, len(rows), len(unmatched)))
    return EXIT_OK
