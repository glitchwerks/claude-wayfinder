"""Characterization tests pinning invariants of the committed held-out corpus."""

from __future__ import annotations

from collections import Counter
from pathlib import Path

import pytest

from spikes.jev_labeler._corpus import RedactionError, assert_redacted, load_rows
from spikes.jev_labeler._eval import scope_routable

_DOCS = Path(__file__).resolve().parents[2] / "docs" / "research"
_CONTEXTS = _DOCS / "2026-06-17-heldout-contexts.jsonl"
_GOLD = _DOCS / "2026-06-17-heldout-gold.jsonl"


@pytest.fixture(scope="module")
def rows():
    loaded, unmatched = load_rows(str(_CONTEXTS), str(_GOLD))
    assert unmatched == []
    return loaded


def test_routable_scope_is_138_with_12_excluded(rows):
    scoped = scope_routable(rows)
    excluded = [r for r in rows if r not in scoped]
    assert len(rows) == 150
    assert len(scoped) == 138
    assert len(excluded) == 12
    assert Counter(r.gold_agent for r in excluded) == {
        "self_handle": 11,
        "mixed_content": 1,
    }


def test_no_corpus_row_is_blocked_by_redaction(rows):
    blocked = []
    for row in rows:
        try:
            assert_redacted(row)
        except RedactionError:
            blocked.append(row.corpus_id)
    assert blocked == []
