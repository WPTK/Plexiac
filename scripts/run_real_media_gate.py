#!/usr/bin/env python3
"""Run the real-media gate against a running instance:

    python scripts/run_real_media_gate.py http://127.0.0.1:PORT [--out DIR] [--sample 24] [--container NAME] [--with-titles]

Exit code 0: every check passed. 1: a check failed. 2: usage error, or the instance did not answer.
See docs/qa/real-media-gate.md.
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gate.real_media import main

if __name__ == "__main__":
    sys.exit(main())
