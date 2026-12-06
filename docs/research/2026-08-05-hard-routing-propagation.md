# X3 Task 1 — Hard-Routing Env Propagation Experiment (#415)

**Date:** 2026-08-08
**Plan:** `docs/superpowers/plans/2026-08-05-x3-hard-routing-flag-flip.md` (Task 1)
**Question:** Does `DISPATCH_HARD_ROUTING_DOMAINS` actually reach the matcher process, and if so, by which propagation mechanism?

## Background

`skills/dispatch/SKILL.md:264` (at HEAD, v2.0.0) ships an uncommented `export DISPATCH_HARD_ROUTING_DOMAINS="is_any"` in the `## Running` block, directly contradicting `README.md:336` and `CHANGELOG.md:9`–`:10`, both of which state the flag ships OFF/unset by default. Live telemetry in `~/.claude/state/dispatch-log.jsonl` (92 `served_arm`-carrying records, all `"lexical"`, all `hard_routing_domains: []`) already showed the flip has not happened in production. The most likely cause: `SKILL.md:264`'s `export` and the dispatch invocation at `:273`–`:274` are separate Bash tool calls — each a fresh shell — so the export does not survive into the dispatch call. This experiment proves or falsifies that mechanism and validates the candidate fix (D-MECH1: a `settings.json` `env` block key) before it is written into real user config.

**Arm A (separate-shell `export`) was deliberately omitted** — it cannot propagate by construction (separate Bash tool calls are separate processes), so running it would produce a tautological pass carrying no information. The operative question it gestures at is already answered by the 92 all-lexical production records above.

## Arm B — env var inline in the same Bash call as dispatch

**Prediction:** `served_arm: "compose"`, `hard_routing_domains: ["is_any"]`.

**Fixture** (`fixture_a.json`):

```json
{"task_description": "check the deploy status and report what failed", "file_paths": [], "agent_mentions": [], "tool_mentions": [], "command_prefix": null, "domain": "is_any", "posture": "operate", "confidence": "high"}
```

**Command:**

```bash
DISPATCH_HARD_ROUTING_DOMAINS="is_any" \
DISPATCH_LOG_PATH="$HOME/AppData/Local/Temp/claude/x3-probe/arm_b.jsonl" \
  "I:/ai/claude/claude-wayfinder/.venv/Scripts/python.exe" -m claude_wayfinder dispatch \
  < "$HOME/AppData/Local/Temp/claude/x3-probe/fixture_a.json" \
  > "$HOME/AppData/Local/Temp/claude/x3-probe/arm_b_stdout.json"
```

**Result:** `served_arm: "compose"`, `hard_routing_domains: ["is_any"]`, `served_decision: "self_handle"` via `posture_routed` (`branch3_ops_veto` / `ops_no_github_signal`). **Prediction confirmed** — the matcher honours the flag when the environment unambiguously carries it. (The specific decision branch — a posture veto to self-handle rather than a hard delegate — is a property of this fixture's posture/confidence combination, not of the propagation mechanism; propagation is what this arm tests.)

## Arm C — `settings.json` `env` block, throwaway probe key

**Prediction:** the probe value should be visible in a fresh session's Bash environment.

With the user's explicit go-ahead, added a throwaway key (never the real flag, so a forgotten cleanup couldn't silently flip anything) to `~/.claude/settings.json`'s `env` block:

```json
"DISPATCH_HARD_ROUTING_PROBE": "is_any"
```

Started a new Claude Code session and ran, in a normal Bash tool call:

```bash
echo "probe=[${DISPATCH_HARD_ROUTING_PROBE}]"
```

**Result:** `probe=[is_any]`. **Prediction confirmed** — the `settings.json` `env` block is read at session start and reaches Bash tool calls in that session. The probe key was removed from `settings.json` immediately after confirmation.

## Verdict

Both arms passed. **D-MECH1 is validated**: setting `DISPATCH_HARD_ROUTING_DOMAINS` in the user's `~/.claude/settings.json` `env` block is a viable, working propagation mechanism for the flag, maintainer-scoped, and does not require a release. Task 4 (the actual flip) can proceed on this mechanism once Tasks 2–3 land and D-SOAK1/D-KC1 are answered.

**Root cause of A2's inert `SKILL.md:264` line is confirmed**, not just inferred: an `export` in one Bash tool call is invisible to a later, separate Bash tool call, because each is a fresh shell process. This is exactly the gap between `SKILL.md:264` and `:273`–`:274`.

**Latent finding (out of scope for X3, flagged per the plan):** `DISPATCH_SHADOW` is set by the identical mechanism at `SKILL.md:257`. Since the mechanism does not propagate via a separate-shell `export`, and `DISPATCH_SHADOW` fails open to ON when absent (unlike `DISPATCH_HARD_ROUTING_DOMAINS`, which fails closed to OFF), the 92 shadow records observed in production are consistent with *zero* env plumbing ever working via `SKILL.md`'s `export` lines — the `DISPATCH_SHADOW` toggle in `plugin.json`'s `shadow_enabled` userConfig may currently do nothing. This should be filed as its own issue by the router; not investigated further here.

## Citations

`skills/dispatch/SKILL.md:257`, `:264`, `:273`–`:274`; `hooks/log-dispatch-decision.js:102`–`:104`; `README.md:336`; `CHANGELOG.md:9`–`:10`; `~/.claude/state/dispatch-log.jsonl` (92-record pre-experiment measurement); `~/.claude/settings.json` `env` block (probe key added and removed in-session, not retained).
