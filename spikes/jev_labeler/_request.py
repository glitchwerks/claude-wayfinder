"""Request builder: corpus row -> Jev Choice request body.

The produced shape (serialized by the Task 3 client) is::

    {"model": str,
     "state": str,
     "questions": [{"name": "agent", "type": "choice",
                    "criteria": {agent_name: description}}]}
"""

from __future__ import annotations

from ._corpus import Row, assert_redacted

# Decision classes / structural targets, not delegatable agents.
_NON_DELEGATABLE = frozenset(
    {"self_handle", "self_handle_unaided", "mixed_content", "needs_more_detail"}
)


def build_state(row: Row) -> str:
    """Compose the dispatch-context input fields into Jev ``state`` text.

    Uses only the input fields (task, files, mentions, command prefix).
    Gold labels (``gold_agent``, ``domain``, ``posture``, ``is_any``,
    ``confidence``) are deliberately never read, so they cannot leak.
    """
    lines = [f"Task: {row.task_description}"]
    if row.file_paths:
        lines.append("Files: " + ", ".join(row.file_paths))
    if row.agent_mentions:
        lines.append("Agents mentioned: " + ", ".join(row.agent_mentions))
    if row.tool_mentions:
        lines.append("Tools mentioned: " + ", ".join(row.tool_mentions))
    if row.command_prefix:
        lines.append(f"Command: {row.command_prefix}")
    return "\n".join(lines)


def build_agent_criteria(catalog_agents: dict[str, str]) -> dict[str, str]:
    """Return the ``{agent_name: description}`` map minus non-delegatable targets."""
    return {
        name: desc
        for name, desc in catalog_agents.items()
        if name not in _NON_DELEGATABLE
    }


def build_request(row: Row, criteria: dict[str, str], *, model: str) -> dict:
    """Build the Jev Choice request body for ``row``.

    Raises:
        RedactionError: if ``row`` looks like it contains a secret; raised
            before any body is built.
    """
    assert_redacted(row)
    return {
        "model": model,
        "state": build_state(row),
        "questions": [{"name": "agent", "type": "choice", "criteria": criteria}],
    }
