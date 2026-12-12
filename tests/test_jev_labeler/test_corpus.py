"""Tests for the jev_labeler corpus loader."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spikes.jev_labeler._corpus import (
    RedactionError,
    Row,
    assert_redacted,
    load_rows,
    pilot_slice,
)


def _ctx(cid: int, text: str = "do a thing") -> dict:
    return {
        "corpus_id": cid,
        "input": {
            "task_description": text,
            "file_paths": ["src/a.py"],
            "agent_mentions": [],
            "tool_mentions": [],
            "command_prefix": None,
        },
    }


def _gold(cid: int, agent: str, posture: str = "build") -> dict:
    return {
        "corpus_id": cid,
        "domain": "code",
        "is_any": False,
        "posture": posture,
        "gold_agent": agent,
        "confidence": "high",
        "disputed": False,
    }


def _write(path: Path, rows: list[dict]) -> str:
    path.write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )
    return str(path)


def _row(cid: int, agent: str, posture: str, text: str = "x") -> Row:
    return Row(
        corpus_id=cid,
        task_description=text,
        file_paths=[],
        agent_mentions=[],
        tool_mentions=[],
        command_prefix=None,
        gold_agent=agent,
        domain="code",
        posture=posture,
        is_any=False,
        confidence="high",
        disputed=False,
    )


def test_join_by_corpus_id_pairs_context_and_gold(tmp_path: Path) -> None:
    ctx = _write(tmp_path / "c.jsonl", [_ctx(1, "alpha"), _ctx(2, "beta")])
    gold = _write(
        tmp_path / "g.jsonl", [_gold(2, "debugger"), _gold(1, "code-writer")]
    )
    rows, unmatched = load_rows(ctx, gold)
    by_id = {r.corpus_id: r for r in rows}
    assert unmatched == []
    assert by_id[1].task_description == "alpha"
    assert by_id[1].gold_agent == "code-writer"
    assert by_id[2].gold_agent == "debugger"
    assert by_id[1].file_paths == ["src/a.py"]
    assert by_id[1].command_prefix is None
    assert by_id[1].confidence == "high"


def test_join_miss_is_reported_not_raised(tmp_path: Path) -> None:
    ctx = _write(tmp_path / "c.jsonl", [_ctx(1), _ctx(2)])
    gold = _write(tmp_path / "g.jsonl", [_gold(2, "debugger"), _gold(3, "x")])
    rows, unmatched = load_rows(ctx, gold)
    assert [r.corpus_id for r in rows] == [2]
    assert sorted(unmatched) == [1, 3]


@pytest.mark.parametrize(
    "secret",
    [
        "use key sk-abcdefghijklmnopqrstuvwx1234 here",
        "mail bob@example.com please",
        r"open C:\Users\alice\project\a.py",
        "see /home/alice/notes.txt",
        "see /Users/alice/notes.txt",
        "token A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p6Q7r8",
    ],
)
def test_assert_redacted_raises_on_planted_secret(secret: str) -> None:
    with pytest.raises(RedactionError):
        assert_redacted(_row(1, "code-writer", "build", text=secret))


@pytest.mark.parametrize(
    "text",
    [
        "edit src/claude_wayfinder/match/_decide.py now",
        "see docs/superpowers/plans/2026-05-20-some-very-long-plan-name.md",
        "app/src/terminal/input.rs and I:/ai/claude/claude-wayfinder/a.py",
        "call test_corpus_eval_something_quite_long_identifier_v2_final",
    ],
)
def test_assert_redacted_allows_paths_and_identifiers(text: str) -> None:
    assert_redacted(_row(1, "code-writer", "build", text=text))


def test_assert_redacted_flags_planted_key_shape_and_email() -> None:
    key = "sk-" + "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5bC7d"
    with pytest.raises(RedactionError):
        assert_redacted(_row(1, "code-writer", "build", text=key))
    with pytest.raises(RedactionError):
        assert_redacted(
            _row(2, "code-writer", "build", text="ping jane.doe@corp.io")
        )


_BLOB = "aB3dE5fG7hJ9kL1mN3pQ5rS7tU9vW1xY3zA5"


@pytest.mark.parametrize(
    "text",
    [f"key is {_BLOB}.", f"token-{_BLOB}", f"Bearer-{_BLOB}"],
)
def test_assert_redacted_flags_blob_touching_punctuation(text: str) -> None:
    with pytest.raises(RedactionError):
        assert_redacted(_row(1, "code-writer", "build", text=text))


@pytest.mark.parametrize(
    "text", ["edit src/foo/_bar.py", "open I:/ai/x/src/foo/_bar.py"]
)
def test_assert_redacted_allows_extension_paths(text: str) -> None:
    assert_redacted(_row(1, "code-writer", "build", text=text))


def test_key_assignment_ignores_prose_but_flags_values() -> None:
    assert_redacted(
        _row(1, "code-writer", "build", text="token: validation required")
    )
    with pytest.raises(RedactionError):
        assert_redacted(
            _row(2, "code-writer", "build", text="api_key: aB3xZ9qP1wE7")
        )


def test_assert_redacted_checks_list_fields_and_passes_clean() -> None:
    clean = _row(1, "code-writer", "build", text="fix the parser")
    assert_redacted(clean)
    dirty = _row(2, "code-writer", "build")
    dirty.file_paths = ["/home/alice/x.py"]
    with pytest.raises(RedactionError):
        assert_redacted(dirty)


def _corpus() -> list[Row]:
    rows = []
    cid = 0
    for agent in ("code-writer", "debugger", "doc-writer", "researcher"):
        for posture in ("build", "review", "research", "plan"):
            for _ in range(3):
                cid += 1
                rows.append(_row(cid, agent, posture))
    return rows


def test_pilot_slice_is_deterministic_and_stratified() -> None:
    rows = _corpus()
    a = pilot_slice(rows, n=8, seed=0)
    b = pilot_slice(list(reversed(rows)), n=8, seed=0)
    assert [r.corpus_id for r in a] == [r.corpus_id for r in b]
    assert len(a) == 8
    assert len({r.corpus_id for r in a}) == 8
    assert {r.gold_agent for r in a} == {
        "code-writer",
        "debugger",
        "doc-writer",
        "researcher",
    }
    postures = {r.posture for r in a}
    assert "build" in postures and "research" in postures


def test_pilot_slice_seed_changes_selection_and_small_input() -> None:
    rows = _corpus()
    ids0 = [r.corpus_id for r in pilot_slice(rows, n=8, seed=0)]
    ids1 = [r.corpus_id for r in pilot_slice(rows, n=8, seed=1)]
    assert ids0 != ids1
    assert len(pilot_slice(rows[:3], n=20)) == 3


@pytest.mark.parametrize(
    "text",
    [
        'Check {"api_key": "sk-REALSECRET"}',
        "Check {'api_key': 'sk-REALSECRET'}",
        'cfg = {"password": "hunter2hunter2"}',
        '"token":"aB3xZ9qP1wE7"',
    ],
)
def test_quoted_key_json_secret_assignment_rejected(text: str) -> None:
    with pytest.raises(RedactionError):
        assert_redacted(_row(1, "code-writer", "build", text=text))
