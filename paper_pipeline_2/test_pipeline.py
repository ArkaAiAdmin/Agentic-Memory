"""Delegate canonical test suite to paper_pipeline/test_pipeline.py."""

from __future__ import annotations

import runpy
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_PP_DIR = _REPO_ROOT / "paper_pipeline"
for _p in (str(_PP_DIR), str(_REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

if __name__ == "__main__":
    _MAIN = str(_PP_DIR / "test_pipeline.py")
    sys.argv[0] = _MAIN
    runpy.run_path(_MAIN, run_name="__main__")
else:
    import paper_pipeline.test_pipeline as _real
    if __name__ in sys.modules:
        from infra._shim import install_shim
        install_shim(__name__, _real)
