"""Re-export canonical implementation from paper_pipeline.crdt_projection."""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PP_DIR = _REPO_ROOT / "paper_pipeline"
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

if __name__ == "__main__":
    _MAIN = str(_PP_DIR / "crdt_projection.py")
    sys.argv[0] = _MAIN
    runpy.run_path(_MAIN, run_name="__main__")
else:
    import paper_pipeline.crdt_projection as _real
    if __name__ in sys.modules:
        from infra._shim import install_shim
        install_shim(__name__, _real)
