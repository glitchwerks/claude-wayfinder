"""Pure metrics: routing-correctness, confidence calibration, summary.

Inputs are the gold ``Row`` list and a prediction list aligned 1:1 with it.
An entry is a ``Prediction`` (scored) or a ``JevError`` (failed: excluded from
agreement and calibration, counted separately).

Conventions:
    * Routing-correctness over zero scored rows is ``0.0``.
    * Calibration bins are ``[lo, hi)`` (lower-inclusive), except the top bin,
      which is closed ``[lo, 1.0]`` so a confidence of exactly 1.0 lands in it.
    * A confidence that is ``None``, non-finite, or outside [0, 1] is excluded
      from the bins (but the prediction still counts toward routing-correctness).
    * Empty bins have ``accuracy == 0.0`` and ``n == 0`` in ``BinStat``; they
      are skipped by the monotonicity check and reported as ``None`` in the
      summary's ``bin_accuracy``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from ._client import JevError, Prediction
from ._corpus import Row


@dataclass
class BinStat:
    """Accuracy of predictions whose confidence falls in ``[lo, hi)``."""

    lo: float
    hi: float
    n: int
    accuracy: float


def _scored(rows: list[Row], preds: list[Prediction | JevError]) -> list[tuple[Row, Prediction]]:
    """Pair each row with its prediction, dropping error entries."""
    if len(rows) != len(preds):
        raise ValueError(f"rows ({len(rows)}) and preds ({len(preds)}) are not aligned")
    return [(r, p) for r, p in zip(rows, preds) if not isinstance(p, JevError)]


def _usable_confidence(value: object) -> float | None:
    """Return ``value`` if it is a finite number in [0, 1], else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) and 0.0 <= number <= 1.0 else None


def routing_correctness(rows: list[Row], preds: list[Prediction | JevError]) -> float:
    """Fraction of scored rows where ``pred.agent == row.gold_agent``.

    Error entries are excluded from the denominator. Returns ``0.0`` when
    no row was scored.
    """
    scored = _scored(rows, preds)
    if not scored:
        return 0.0
    return sum(p.agent == r.gold_agent for r, p in scored) / len(scored)


def calibration_bins(
    rows: list[Row], preds: list[Prediction | JevError], *, bins: int = 5
) -> list[BinStat]:
    """Accuracy per equal-width confidence bin over [0, 1].

    Predictions with unusable confidence are excluded (see module docs).
    """
    if bins < 1:
        raise ValueError("bins must be >= 1")
    hits = [0] * bins
    counts = [0] * bins
    for r, p in _scored(rows, preds):
        conf = _usable_confidence(p.confidence)
        if conf is None:
            continue
        idx = min(int(conf * bins), bins - 1)
        counts[idx] += 1
        hits[idx] += p.agent == r.gold_agent
    return [
        BinStat(
            lo=i / bins,
            hi=(i + 1) / bins,
            n=counts[i],
            accuracy=hits[i] / counts[i] if counts[i] else 0.0,
        )
        for i in range(bins)
    ]


def summarize(rows: list[Row], preds: list[Prediction | JevError]) -> dict:
    """Headline metrics as a plain dict.

    Keys: ``rc_scored`` (correct / scored rows; alias ``routing_correctness``),
    ``rc_all`` (correct / every joined row in the rows passed in, errors
    counting as misses; the caller passes the routable-scoped set, the
    denominator the incumbent 0.7391 bar uses, so this is the figure to compare
    against it), ``joined`` (row count), ``coverage`` (scored / joined),
    ``scored``, ``errors``,
    ``excluded_confidence`` (scored predictions with unusable confidence),
    ``bins`` (list of ``BinStat``), ``bin_accuracy`` (per-bin accuracy,
    ``None`` for empty bins), ``nonempty_bins`` and ``monotonic`` (True iff
    accuracy never drops from one non-empty bin to the next; vacuously True
    when ``nonempty_bins < 2``, i.e. it then carries no calibration signal).
    """
    scored = _scored(rows, preds)
    stats = calibration_bins(rows, preds)
    accuracies = [b.accuracy for b in stats if b.n]
    rc_scored = routing_correctness(rows, preds)
    correct = sum(p.agent == r.gold_agent for r, p in scored)
    return {
        "routing_correctness": rc_scored,
        "rc_scored": rc_scored,
        "rc_all": correct / len(rows) if rows else 0.0,
        "joined": len(rows),
        "coverage": len(scored) / len(rows) if rows else 0.0,
        "nonempty_bins": len(accuracies),
        "scored": len(scored),
        "errors": len(preds) - len(scored),
        "excluded_confidence": sum(
            _usable_confidence(p.confidence) is None for _, p in scored
        ),
        "bins": stats,
        "bin_accuracy": [b.accuracy if b.n else None for b in stats],
        "monotonic": all(a <= b for a, b in zip(accuracies, accuracies[1:])),
    }
