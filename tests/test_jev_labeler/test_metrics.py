"""Tests for gold-agreement and calibration metrics. Pure in-memory data."""

from __future__ import annotations

import pytest

from spikes.jev_labeler._client import JevError, Prediction
from spikes.jev_labeler._corpus import Row
from spikes.jev_labeler._metrics import (
    BinStat,
    calibration_bins,
    routing_correctness,
    summarize,
)


def _row(cid: int, gold: str = "a") -> Row:
    return Row(
        corpus_id=cid,
        task_description="t",
        file_paths=[],
        agent_mentions=[],
        tool_mentions=[],
        command_prefix=None,
        gold_agent=gold,
        domain="d",
        posture="build",
        is_any=False,
        confidence="high",
        disputed=False,
    )


def _pred(agent: str, conf: float | None) -> Prediction:
    return Prediction(agent=agent, confidence=conf, probabilities={}, raw={})


def _err(cid: int) -> JevError:
    return JevError(corpus_id=cid, kind="api", detail="HTTP 500")


def test_summarize_reports_rc_scored_and_rc_all_and_coverage():
    rows = [_row(i) for i in range(4)]
    preds = [_pred("a", 0.9), _pred("b", 0.9), _err(2), _err(3)]
    s = summarize(rows, preds)
    assert s["rc_scored"] == 0.5  # 1 of 2 scored
    assert s["rc_all"] == 0.25  # 1 of 4 joined rows; errors are misses
    assert s["routing_correctness"] == s["rc_scored"]
    assert s["joined"] == 4
    assert s["coverage"] == 0.5


def test_summarize_nonempty_bins_count():
    rows = [_row(i) for i in range(3)]
    preds = [_pred("a", 0.1), _pred("a", 0.9), _pred("a", 0.95)]
    assert summarize(rows, preds)["nonempty_bins"] == 2
    assert summarize([], [])["coverage"] == 0.0


def test_rc_ignores_error_rows():
    rows = [_row(1), _row(2), _row(3), _row(4)]
    preds = [_pred("a", 0.9), _pred("b", 0.9), _err(3), _pred("a", 0.5)]
    # 2 of the 3 scored rows are correct; the error row is not in the denominator.
    assert routing_correctness(rows, preds) == pytest.approx(2 / 3)


def test_rc_all_errors_is_zero_not_a_crash():
    rows = [_row(1), _row(2)]
    assert routing_correctness(rows, [_err(1), _err(2)]) == 0.0
    assert routing_correctness([], []) == 0.0


def test_calibration_bins_partition_confidence():
    rows = [_row(i) for i in range(5)]
    preds = [
        _pred("a", 0.05),  # bin 0, correct
        _pred("b", 0.25),  # bin 1, wrong
        _pred("a", 0.45),  # bin 2, correct
        _pred("a", 0.65),  # bin 3, correct
        _pred("b", 0.95),  # bin 4, wrong
    ]
    bins = calibration_bins(rows, preds, bins=5)
    assert [b.lo for b in bins] == pytest.approx([0.0, 0.2, 0.4, 0.6, 0.8])
    assert [b.hi for b in bins] == pytest.approx([0.2, 0.4, 0.6, 0.8, 1.0])
    assert [b.n for b in bins] == [1, 1, 1, 1, 1]
    assert [b.accuracy for b in bins] == [1.0, 0.0, 1.0, 1.0, 0.0]
    assert isinstance(bins[0], BinStat)


def test_bin_edges_lower_inclusive_and_one_in_top_bin():
    rows = [_row(i) for i in range(3)]
    preds = [_pred("a", 0.0), _pred("a", 0.2), _pred("a", 1.0)]
    bins = calibration_bins(rows, preds, bins=5)
    # 0.0 -> bin 0; 0.2 sits on a boundary and belongs to the upper bin; 1.0 -> top bin.
    assert [b.n for b in bins] == [1, 1, 0, 0, 1]


def test_out_of_range_confidence_excluded_and_counted():
    rows = [_row(i) for i in range(5)]
    preds = [
        _pred("a", 0.9),
        _pred("a", None),
        _pred("a", 1.5),
        _pred("a", -0.1),
        _pred("a", float("nan")),
    ]
    bins = calibration_bins(rows, preds)
    assert sum(b.n for b in bins) == 1
    s = summarize(rows, preds)
    assert s["excluded_confidence"] == 4
    # Excluded-confidence predictions still count toward routing correctness.
    assert s["routing_correctness"] == 1.0


def test_monotonic_flag_detects_inversion():
    rows = [_row(i) for i in range(4)]
    # Low-confidence bin is correct, high-confidence bin is wrong: inverted.
    preds = [_pred("a", 0.1), _pred("a", 0.15), _pred("b", 0.9), _pred("b", 0.95)]
    assert summarize(rows, preds)["monotonic"] is False


def test_monotonic_true_and_empty_bins_do_not_break_it():
    rows = [_row(i) for i in range(4)]
    # Bins 1-3 empty; accuracy rises from bin 0 to bin 4.
    preds = [_pred("b", 0.1), _pred("a", 0.15), _pred("a", 0.9), _pred("a", 0.95)]
    s = summarize(rows, preds)
    assert s["monotonic"] is True
    assert s["bin_accuracy"] == [0.5, None, None, None, 1.0]


def test_summarize_counts_errors():
    rows = [_row(1), _row(2), _row(3)]
    preds = [_pred("a", 0.8), _err(2), _err(3)]
    s = summarize(rows, preds)
    assert s["errors"] == 2
    assert s["scored"] == 1
    assert s["routing_correctness"] == 1.0
    assert s["excluded_confidence"] == 0


def test_misaligned_lengths_raise():
    with pytest.raises(ValueError):
        routing_correctness([_row(1)], [])
