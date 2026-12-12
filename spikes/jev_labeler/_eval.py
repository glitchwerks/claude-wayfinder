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

from claude_wayfinder.match_filters import is_agent_routable

from ._client import (
    ApiError,
    JevClient,
    JevError,
    MalformedResponse,
    MissingKeyError,
    Prediction,
)
from ._corpus import RedactionError, Row, load_rows, pilot_slice
from ._metrics import summarize
from ._pilot import PilotResult, run_pilot
from ._request import NON_DELEGATABLE, build_agent_criteria, build_request

EXIT_OK = 0
EXIT_PILOT_FAILED = 1

# GPT-labeler routing-correctness bar the Jev labeler must meet.
GPT_LABELER_BAR = 0.7391
# Per-axis GO bars (design); reported as pending until an agent->axis mapping
# is wired in.
DOMAIN_BAR = 0.696
POSTURE_BAR = 0.841

# Minimum fraction of joined rows that must be scored (not errored) for a GO.
MIN_COVERAGE = 0.95

_CALL_ERRORS = (ApiError, MalformedResponse)
# Never per-row failures: abort the run loudly instead of recording a JevError.
_ABORT_ERRORS = (MissingKeyError, RedactionError)


def _catalog_path() -> Path:
    """Resolve the dispatch catalog (env override, then canonical default)."""
    env = os.environ.get("DISPATCH_CATALOG_PATH")
    if env:
        return Path(env)
    base = Path(os.environ.get("CLAUDE_HOME") or Path.home() / ".claude")
    return base / "state" / "dispatch-catalog.json"


def load_catalog_agents() -> dict[str, str]:
    """Return ``{agent_name: description}`` for routable catalog agents.

    Filtered with the matcher's own ``is_agent_routable`` so the candidate
    pool matches the incumbent's (no router agent, no dormant plugin agents).
    """
    data = json.loads(_catalog_path().read_text(encoding="utf-8"))
    return {
        e["name"]: (e.get("description") or "").strip()
        for e in data.get("entries", [])
        if e.get("kind") == "agent"
        and e.get("name")
        and is_agent_routable(
            name=e["name"],
            kind="agent",
            source=e.get("source") or "owned",
            routable=e.get("routable", True),
        )
    }


def scope_routable(rows: list[Row]) -> list[Row]:
    """Drop gold rows Jev structurally cannot output (the incumbent's scope).

    The 0.7391 bar is measured on routable rows only; gold targets in
    ``NON_DELEGATABLE`` are removed from the criteria so they would be
    unavoidable misses.
    """
    return [r for r in rows if r.gold_agent not in NON_DELEGATABLE]


def _run_batch(rows, client, criteria, model) -> list[Prediction | JevError]:
    """Classify every row, keeping the result list 1:1 aligned with ``rows``.

    Any single-row failure becomes a ``JevError`` so one bad row never discards
    a paid batch. ``ApiError`` / ``MalformedResponse`` carry the client's
    already-sanitised message; any other exception records only its class name
    (``str(exc)`` could carry a key or body). ``MissingKeyError`` and
    ``RedactionError`` still propagate.
    """
    valid_agents = set(criteria)
    results: list[Prediction | JevError] = []
    for row in rows:
        body = build_request(row, criteria, model=model)  # RedactionError aborts
        try:
            results.append(client.classify(body, valid_agents))
        except _ABORT_ERRORS:
            raise
        except _CALL_ERRORS as exc:
            results.append(
                JevError(
                    corpus_id=row.corpus_id, kind=type(exc).__name__, detail=str(exc)
                )
            )
        except Exception as exc:  # noqa: BLE001 - isolate any per-row failure
            kind = type(exc).__name__
            results.append(
                JevError(
                    corpus_id=row.corpus_id,
                    kind=kind,
                    detail=f"unexpected {kind} (message withheld)",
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


def _verdict(metrics: dict) -> str:
    """Return the GO/NO-GO line.

    The bar is compared against ``rc_all`` (errors count as misses), matching
    the incumbent's routable-scoped denominator (non-routable gold rows are
    already dropped by ``scope_routable``); ``rc_scored`` is informational.
    """
    rc_all = round(metrics["rc_all"], 4)  # the incumbent bar is 4-dp rounded
    coverage = metrics["coverage"]
    checks = (
        (
            coverage >= MIN_COVERAGE,
            f"insufficient coverage: {metrics['scored']}/{metrics['joined']} rows"
            f" scored ({coverage:.1%} < {MIN_COVERAGE:.0%} floor)",
        ),
        (rc_all >= GPT_LABELER_BAR, f"RC (routable-scoped rows) {rc_all:.4f} < {GPT_LABELER_BAR}"),
        (metrics["monotonic"], "calibration is not monotonic"),
        (
            metrics["nonempty_bins"] >= 2,
            f"calibration has no signal ({metrics['nonempty_bins']} non-empty"
            " bin(s); monotonicity is vacuous)",
        ),
    )
    failed = [msg for ok, msg in checks if not ok]
    if failed:
        return "NO-GO: " + "; ".join(failed) + "."
    return (
        "GO (provisional): coverage, RC (routable-scoped rows) and calibration pass."
        " NOT YET CHECKED: per-axis agreement (not wired in Phase A),"
        " systematic failure of any single decision class, cost/latency"
        " within budget, and the kernel-baseline comparison."
    )


def _full_report(
    model: str, metrics: dict, n_rows: int, join_miss: int, n_excluded: int = 0
) -> str:
    verdict = _verdict(metrics)
    monotonic = metrics["monotonic"]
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
        f"- RC (routable-scoped joined rows, errors count as misses): {metrics['rc_all']:.4f}"
        " <- compared to the bar",
        f"- RC (scored rows only): {metrics['rc_scored']:.4f}",
        f"- Coverage: {metrics['scored']}/{metrics['joined']} rows scored"
        f" ({metrics['coverage']:.1%}; floor {MIN_COVERAGE:.0%})",
        f"- Scope: scored {metrics['scored']} of {metrics['joined']} routable"
        f" rows ({n_excluded} non-routable gold rows excluded to match the"
        " incumbent 138-row scope)",
        f"- GPT-labeler bar: {GPT_LABELER_BAR} (routable-scoped denominator)",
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
        f"Confidence monotonic: {monotonic}"
        f" ({metrics['nonempty_bins']} non-empty bin(s))",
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
    pilot_out_path: str | None = None,
) -> int:
    """Run the pilot gate and (if it passes) the full held-out batch.

    ``client=None`` lazily constructs a real :class:`JevClient` (reads
    ``JEV_API_KEY``); tests always inject a stub. The pilot report goes to
    ``pilot_out_path`` (default: ``out_path``) so a pilot-only or pilot-failed
    run can be kept from overwriting the full report at ``out_path``.

    Returns:
        ``EXIT_OK`` if the pilot passed (and the full run completed unless
        ``pilot_only``), else ``EXIT_PILOT_FAILED``.
    """
    rows, unmatched = load_rows(contexts_path, gold_path)
    criteria = build_agent_criteria(load_catalog_agents())
    if client is None:
        client = JevClient(model=model)

    all_rows = rows
    rows = scope_routable(all_rows)  # same scope for pilot slice and full batch
    n_excluded = len(all_rows) - len(rows)

    pilot = run_pilot(pilot_slice(rows), client, criteria, model=model)
    if pilot_only or not pilot.passed:
        _write(
            pilot_out_path or out_path,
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
    _write(
        out_path,
        _full_report(model, metrics, len(all_rows), len(unmatched), n_excluded),
    )
    return EXIT_OK
