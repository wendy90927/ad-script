#!/usr/bin/env python3
"""Compatibility entry point for earlier callers. Export directly without signing off."""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from validate_and_export import main

if __name__ == "__main__":
    legacy = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    legacy.add_argument("--source")
    legacy.add_argument("--scope")
    _, remaining = legacy.parse_known_args()
    raise SystemExit(main(remaining))
