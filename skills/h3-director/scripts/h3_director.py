#!/usr/bin/env python3
"""Standalone entrypoint for the h3-director Agent Skill CLI."""
from __future__ import annotations

import os
import sys
from pathlib import Path

os.environ.setdefault("STUDIO_BASE_URL", "https://studio.ai4all.me")

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from agent_kit.studio_cli import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main())
