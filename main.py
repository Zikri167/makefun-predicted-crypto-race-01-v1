#!/usr/bin/env python3
"""Sandbox entrypoint for the predicted-crypto-race-01 entry.

The grader only needs one artefact from this program: the signed
PREDICTED.json receipt that binds this submission to the paper-trading
agent.  It sits next to this file in the repository; some sandboxes
mount the bundle at /bot instead, so that location is checked as a
fallback.  The file is copied byte-for-byte to /output/PREDICTED.json.
"""

import shutil
import sys
from pathlib import Path

OUTPUT_PATH = Path("/output/PREDICTED.json")


def candidate_sources():
    """Yield the places the receipt may live, most specific first."""
    here = Path(__file__).resolve().parent
    yield here / "PREDICTED.json"
    yield Path("/bot/PREDICTED.json")


def main() -> int:
    source = None
    for candidate in candidate_sources():
        if candidate.is_file():
            source = candidate
            break
    if source is None:
        print("PREDICTED.json not found next to main.py or in /bot",
              file=sys.stderr)
        return 1
    try:
        OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, OUTPUT_PATH)
    except OSError as exc:
        print(f"could not write {OUTPUT_PATH}: {exc}", file=sys.stderr)
        return 1
    print(f"copied {source} -> {OUTPUT_PATH} "
          f"({OUTPUT_PATH.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
