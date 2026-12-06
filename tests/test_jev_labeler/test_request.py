"""Tests for the jev_labeler request builder."""

from __future__ import annotations

import pytest

from spikes.jev_labeler._corpus import RedactionError, Row
from spikes.jev_labeler._request import (
    build_agent_criteria,
    build_request,
    build_state,
)


def _row(**over) -> Row:
    base = dict(
        corpus_id=1,
        task_description="Fix the flaky retry logic in the sync worker",
        file_paths=["src/sync/worker.py", "tests/test_worker.py"],
        agent_mentions=["code-writer"],
        tool_mentions=["Bash", "Edit"],
        command_prefix="/fix",
        gold_agent="zzgoldagent",
        domain="zzdomainlabel",
        posture="zzposturelabel",
        is_any=True,
        confidence="zzconfidencelabel",
        disputed=False,
    )
    base.update(over)
    return Row(**base)


CATALOG = {
    "code-writer": "Writes code.",
    "debugger": "Fixes bugs.",
    "self_handle": "x",
    "self_handle_unaided": "x",
    "mixed_content": "x",
    "needs_more_detail": "x",
}


def test_build_state_includes_task_and_signals():
    state = build_state(_row())
    for expected in (
        "Fix the flaky retry logic",
        "src/sync/worker.py",
        "tests/test_worker.py",
        "code-writer",
        "Bash",
        "Edit",
        "/fix",
    ):
        assert expected in state


def test_build_state_omits_gold_labels():
    state = build_state(_row())
    for leaked in (
        "zzgoldagent",
        "zzdomainlabel",
        "zzposturelabel",
        "zzconfidencelabel",
    ):
        assert leaked not in state


def test_build_state_handles_empty_signals():
    state = build_state(
        _row(file_paths=[], agent_mentions=[], tool_mentions=[], command_prefix=None)
    )
    assert "Fix the flaky retry logic" in state
    assert "None" not in state


def test_criteria_excludes_self_handle_and_mixed_content_targets():
    criteria = build_agent_criteria(CATALOG)
    assert criteria == {"code-writer": "Writes code.", "debugger": "Fixes bugs."}


def test_build_request_calls_redaction_guard_first():
    bad = _row(task_description="use api_key=Abcd1234Efgh5678")
    with pytest.raises(RedactionError):
        build_request(bad, {"a": "b"}, model="m")


def test_request_shape_matches_jev_choice_schema():
    criteria = {"code-writer": "Writes code."}
    req = build_request(_row(), criteria, model="jev-x")
    assert set(req) == {"model", "state", "questions"}
    assert req["model"] == "jev-x"
    assert req["state"] == build_state(_row())
    assert req["questions"] == [
        {"name": "agent", "type": "choice", "criteria": criteria}
    ]
