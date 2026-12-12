"""Stage A0 pilot gate: validate the request/response MECHANISM on a small slice.

A pilot PASS means the plumbing works (requests round-trip, responses are
schema-valid, latency is sane, output is non-degenerate) and the full run may
proceed. It is NOT the accuracy GO/NO-GO gate.
"""

from __future__ import annotations

import statistics
import time
from dataclasses import dataclass

from ._client import ApiError, MalformedResponse, Prediction
from ._corpus import Row
from ._request import build_request

# Generous mechanism-smoke envelope for the median per-call wall-clock time;
# this is not a performance benchmark. Tunable via ``max_median_latency_ms``.
DEFAULT_MAX_MEDIAN_LATENCY_MS = 2000.0

# Per-call failures that must not abort the slice. (``_client.JevError`` is a
# per-row record dataclass, not an exception, so it cannot be caught.)
_CALL_ERRORS = (ApiError, MalformedResponse)


@dataclass
class PilotResult:
    """Outcome of the Stage A0 pilot gate."""

    n: int
    round_tripped: int
    schema_valid: int
    errors: int
    median_latency_ms: float
    degenerate: bool
    passed: bool
    reasons: list[str]


def run_pilot(
    rows: list[Row],
    client,
    criteria: dict[str, str],
    *,
    model: str,
    max_median_latency_ms: float = DEFAULT_MAX_MEDIAN_LATENCY_MS,
) -> PilotResult:
    """Run ``rows`` through ``client`` and apply the pilot gate.

    ``client.classify`` already enforces response shape, so every returned
    prediction counts as both round-tripped and schema-valid. A raised
    ``ApiError`` / ``MalformedResponse`` counts as an error and never aborts
    the slice; other exceptions (e.g. ``MissingKeyError``, redaction failures)
    are configuration/corpus faults and propagate.

    Conventions:
        * ``median_latency_ms`` covers successful calls only and is 0.0 when
          none succeeded (the round-trip gate fails in that case anyway).
        * Degenerate means fewer than 2 distinct predicted agents, or fewer
          than 2 distinct confidences. ``None`` confidences are ignored, so
          if no prediction carries a confidence, confidence is treated as
          constant (degenerate).
        * ``max_median_latency_ms`` defaults to 2000.0 ms.
    """
    valid_agents = set(criteria)
    predictions: list[Prediction] = []
    latencies_ms: list[float] = []
    errors = 0
    for row in rows:
        body = build_request(row, criteria, model=model)
        start = time.perf_counter()
        try:
            pred = client.classify(body, valid_agents)
        except _CALL_ERRORS:
            errors += 1
            continue
        latencies_ms.append((time.perf_counter() - start) * 1000.0)
        predictions.append(pred)

    n = len(rows)
    round_tripped = len(predictions)
    schema_valid = round_tripped
    median_ms = statistics.median(latencies_ms) if latencies_ms else 0.0

    reasons: list[str] = []
    if round_tripped != n:
        reasons.append(f"round-trip: {round_tripped}/{n} succeeded")
    if errors:
        reasons.append(f"errors: {errors} call(s) failed")
    if median_ms > max_median_latency_ms:
        reasons.append(
            f"latency: median {median_ms:.1f} ms exceeds {max_median_latency_ms:.1f} ms"
        )

    degenerate = False
    if len({p.agent for p in predictions}) < 2:
        degenerate = True
        reasons.append("degenerate: fewer than 2 distinct predicted agents")
    if len({p.confidence for p in predictions if p.confidence is not None}) < 2:
        degenerate = True
        reasons.append("degenerate: confidence is constant")

    return PilotResult(
        n=n,
        round_tripped=round_tripped,
        schema_valid=schema_valid,
        errors=errors,
        median_latency_ms=median_ms,
        degenerate=degenerate,
        passed=not reasons,
        reasons=reasons,
    )
