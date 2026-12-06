"""CLI: ``python -m spikes.jev_labeler --contexts C --gold G [--pilot-only]``."""

from __future__ import annotations

import argparse
import sys

from ._eval import run_eval

DEFAULT_OUT = "docs/research/2026-12-06-jev-labeler-shadow-eval.md"
DEFAULT_PILOT_OUT = "docs/research/2026-12-06-jev-labeler-shadow-eval-pilot.md"
DEFAULT_MODEL = "jev-default"  # PLACEHOLDER: operator sets the real model id


def build_parser() -> argparse.ArgumentParser:
    """Build the argument parser."""
    p = argparse.ArgumentParser(prog="python -m spikes.jev_labeler")
    p.add_argument("--contexts", required=True, help="contexts JSONL path")
    p.add_argument("--gold", required=True, help="gold-label JSONL path")
    p.add_argument("--pilot-only", action="store_true", help="stop after the pilot")
    p.add_argument(
        "--out",
        default=None,
        help="report output path; if set it is used for whichever report is"
        f" produced (pilot or full). Defaults: full {DEFAULT_OUT}, pilot"
        f" {DEFAULT_PILOT_OUT}",
    )
    p.add_argument("--model", default=DEFAULT_MODEL, help="Jev model id")
    return p


def main(argv: list[str] | None = None, client=None) -> int:
    """Parse ``argv`` and run the eval; ``client`` is a test-injection seam."""
    args = build_parser().parse_args(argv)
    return run_eval(
        args.contexts,
        args.gold,
        model=args.model,
        out_path=args.out or DEFAULT_OUT,
        client=client,
        pilot_only=args.pilot_only,
        pilot_out_path=args.out or DEFAULT_PILOT_OUT,
    )


if __name__ == "__main__":
    sys.exit(main())
