#!/usr/bin/env python3
"""Run from a source checkout with python3 -IB, without installing a package."""
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from hermes_compute.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
