"""Director CLI & Skill Kit for ai4all-studio (Issue #15)."""
from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = str(Path(__file__).resolve().parent.parent)
if _REPO_ROOT not in sys.path:
    sys.path.append(_REPO_ROOT)

__version__ = "0.1.0"
