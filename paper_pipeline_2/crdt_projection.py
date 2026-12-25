"""Re-export canonical implementation from ../paper_pipeline/crdt_projection.py."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

_CANONICAL = Path(__file__).resolve().parent.parent / "paper_pipeline" / "crdt_projection.py"
_MOD_NAME = "__main__" if __name__ == "__main__" else f"_paper_pipeline_canon_{__name__.replace('.', '_')}"
_SPEC = importlib.util.spec_from_file_location(_MOD_NAME, _CANONICAL)
if _SPEC is None or _SPEC.loader is None:
    raise ImportError(f"Could not load canonical module: {_CANONICAL}")
_MOD = importlib.util.module_from_spec(_SPEC)
if _MOD_NAME != "__main__":
    sys.modules[_MOD_NAME] = _MOD
_SPEC.loader.exec_module(_MOD)
if _MOD_NAME != "__main__":
    globals().update({k: v for k, v in _MOD.__dict__.items() if not k.startswith("__")})
