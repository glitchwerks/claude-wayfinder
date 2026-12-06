"""CLI: ``python -m spikes.jev_labeler --contexts C --gold G [--pilot-only]``."""

from __future__ import annotations

import argparse
import sys

from ._eval import run_eval

DEFAULT_OUT = "docs/research/2026-12-06-jev-labeler-shadow-eval.md"
DEFAULT_MODEL = "jev-default"  # PLACEHOLDER: operator sets the real model id


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    p = argparse.ArgumentParser(prog="python -m spikes.jev_labeler")
    p.add_argument("--contexts", required=True, help="contexts JSONL path")
    p.add_argument("--gold", required=True, help="gold-label JSONL path")
    p.add_argument("--pilot-only", action="store_true", help="stop after the pilot")
    p.add_argument("--out", default=DEFAULT_OUT, help="report output path")
    p.add_argument("--model", default=DEFAULT_MODEL, help="Jev model id")
    return p


def main(argv: list[str] | None = None, client=None) -> int:
    """Parse ``argv`` and run the eval; ``client`` is a test-injection seam."""
    args = build_parser().parse_args(argv)
    return run_eval(
        args.contexts,
        args.gold,
        model=args.model,
        out_path=args.out,
        client=client,
        pilot_only=args.pilot_only,
    )


if __name__ == "__main__":
    sys.exit(main())
