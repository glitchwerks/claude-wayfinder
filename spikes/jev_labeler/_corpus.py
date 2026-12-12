"""Corpus loader: join contexts to gold labels, redact-guard, pilot sample."""

from __future__ import annotations

import json
import random
import re
from dataclasses import dataclass, fields
from itertools import zip_longest

# Deny patterns guarding against sending real secrets / PII to a network.
# Deliberately conservative: a false positive blocks a row (safe); a false
# negative leaks data.
_DENY_PATTERNS: dict[str, re.Pattern[str]] = {
    "api-key-prefix": re.compile(r"\b(?:sk|pk|ghp|gho|xox[bap])[-_][A-Za-z0-9_-]{16,}"),
    "aws-key-id": re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    # The value must not be a plain lowercase word (prose such as
    # "token: validation"); digits, capitals or symbols make it a hit. The key
    # may be quoted (JSON/dict style: "api_key": "..."); an optional quote
    # after the key is what matches that form (a quoted value was already
    # caught by the optional quote before the value).
    "key-assignment": re.compile(
        r"(?i)\b(?:api[_-]?key|secret|token|password|passwd)\b[\"']?\s*[:=]\s*"
        r"[\"']?(?-i:(?![a-z]+(?:\s|$)))\S{8,}"
    ),
    # High-entropy base64/hex blob: 32+ alnum chars mixing letters and
    # digits. Not preceded by a path char ([\w/.]) and not followed by
    # [\w/-] or ".<word>" (a file extension), so path segments and
    # identifiers never match, while "token-<blob>" and a sentence-final
    # "<blob>." do. Also blocks 40-hex git SHAs: intentional, conservative.
    # Deliberate tradeoff: a blob with an interior "/" is NOT flagged,
    # since that is exactly the shape of file paths (would re-block ~12%
    # of the vetted held-out corpus). Do not "fix".
    "secret-blob": re.compile(
        r"(?<![\w/.])(?=[A-Za-z0-9+=]*[A-Za-z])(?=[A-Za-z0-9+=]*\d)"
        r"[A-Za-z0-9+=]{32,}(?![\w/-]|\.\w)"
    ),
    "email": re.compile(r"\b[\w.+-]+@[\w-]+(?:\.[\w-]+)+\b"),
    "home-path-windows": re.compile(r"(?i)\b[a-z]:[/\x5c]+users[/\x5c]+\S"),
    "home-path-posix": re.compile(r"(?:^|[\s\"'=(])/(?:home|Users)/\w"),
}


class RedactionError(ValueError):
    """Raised when a row field matches a secret/PII deny pattern."""


@dataclass
class Row:
    """One corpus context joined with its gold label."""

    corpus_id: int
    task_description: str
    file_paths: list[str]
    agent_mentions: list[str]
    tool_mentions: list[str]
    command_prefix: str | None
    gold_agent: str
    domain: str
    posture: str
    is_any: bool
    confidence: str
    disputed: bool


def _read_jsonl(path: str) -> list[dict]:
    with open(path, encoding="utf-8") as f:
        return [json.loads(line) for line in f if line.strip()]


def load_rows(
    contexts_path: str, gold_path: str
) -> tuple[list[Row], list[int]]:
    """Join context and gold JSONL files by ``corpus_id``.

    Args:
        contexts_path: JSONL of ``{"corpus_id", "input": {...}}`` rows.
        gold_path: JSONL of label rows keyed by ``corpus_id``.

    Returns:
        ``(rows, unmatched)``: joined rows in context-file order, and the
        sorted ids present in only one file. Misses are never raised.
    """
    contexts = {c["corpus_id"]: c["input"] for c in _read_jsonl(contexts_path)}
    gold = {g["corpus_id"]: g for g in _read_jsonl(gold_path)}
    rows = []
    for cid, inp in contexts.items():
        g = gold.get(cid)
        if g is None:
            continue
        rows.append(
            Row(
                corpus_id=cid,
                task_description=inp["task_description"],
                file_paths=list(inp.get("file_paths") or []),
                agent_mentions=list(inp.get("agent_mentions") or []),
                tool_mentions=list(inp.get("tool_mentions") or []),
                command_prefix=inp.get("command_prefix"),
                gold_agent=g["gold_agent"],
                domain=g["domain"],
                posture=g["posture"],
                is_any=g["is_any"],
                confidence=g["confidence"],
                disputed=g["disputed"],
            )
        )
    unmatched = sorted(set(contexts) ^ set(gold))
    return rows, unmatched


def assert_redacted(row: Row) -> None:
    """Raise if any text field of ``row`` matches a secret/PII pattern.

    Checks every string field, including list elements, against the
    ``_DENY_PATTERNS`` set: API-key/token shapes, emails, and absolute
    user-home paths.

    Raises:
        RedactionError: naming the field and the pattern that matched.
    """
    for f in fields(row):
        value = getattr(row, f.name)
        texts = value if isinstance(value, list) else [value]
        for text in texts:
            if not isinstance(text, str):
                continue
            for name, pattern in _DENY_PATTERNS.items():
                if pattern.search(text):
                    raise RedactionError(
                        f"corpus_id={row.corpus_id} field={f.name!r} "
                        f"matched deny pattern {name!r}"
                    )


def _interleave(groups: list[list[Row]]) -> list[Row]:
    """Round-robin across groups, skipping exhausted ones."""
    return [r for tier in zip_longest(*groups) for r in tier if r is not None]


def pilot_slice(rows: list[Row], n: int = 20, *, seed: int = 0) -> list[Row]:
    """Deterministically sample ``n`` rows stratified by ``gold_agent``.

    Round-robins across agents; within an agent, round-robins across
    posture buckets with ``build`` first, then ``research``, so both are
    represented whenever present. Input order does not matter.

    Args:
        rows: Candidate rows.
        n: Maximum rows to return.
        seed: Seed for the within-bucket shuffle and agent order.

    Returns:
        Up to ``n`` rows (fewer if ``rows`` is smaller).
    """
    rng = random.Random(seed)
    by_agent: dict[str, dict[str, list[Row]]] = {}
    for r in sorted(rows, key=lambda r: r.corpus_id):
        by_agent.setdefault(r.gold_agent, {}).setdefault(r.posture, []).append(r)

    priority = {"build": 0, "research": 1}
    per_agent = []
    for agent in sorted(by_agent):
        buckets = by_agent[agent]
        ordered = sorted(buckets, key=lambda p: (priority.get(p, 2), p))
        for p in ordered:
            rng.shuffle(buckets[p])
        per_agent.append(_interleave([buckets[p] for p in ordered]))
    rng.shuffle(per_agent)
    return _interleave(per_agent)[:n]
