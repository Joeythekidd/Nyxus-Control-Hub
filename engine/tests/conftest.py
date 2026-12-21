"""pytest bootstrap: make `nyxus_board` importable from engine/src without installing it.

`python3 -m unittest discover -s tests` (run inside engine/ with PYTHONPATH=src)
does not need this file; `pytest engine/tests` from anywhere does.
"""

from __future__ import annotations

import sys
from pathlib import Path

SRC = str(Path(__file__).resolve().parent.parent / "src")
if SRC not in sys.path:
    sys.path.insert(0, SRC)
