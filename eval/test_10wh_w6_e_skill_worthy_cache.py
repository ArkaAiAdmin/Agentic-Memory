"""Tests for AM Wave-6 Lane W6-E: test-safe optional import caching in skill_extractor."""

from __future__ import annotations

import importlib
import importlib.util
import re
import sys
import threading
import types
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import skill_extractor as se


def _reference_is_skill_worthy(content: str, category: str = "") -> bool:
    """Reference implementation matching the pre-W6-E regex fallback semantics."""
    if not content or len(content) < 25:
        return False
    if se._AUTO_SAVE_MARKER_RE.search(content) or se._AUTO_SAVE_HEADER_RE.search(content):
        return False
    if se._JUNK_TOOL_ECHO_MARKERS.search(content):
        return False

    strong = sum(1 for p in se._STRONG_PROCEDURAL_PATTERNS if p.search(content))
    weak = sum(1 for p in se._WEAK_PROCEDURAL_PATTERNS if p.search(content))
    onnx_vocab_hits = {
        w
        for w in re.findall(r"\b\w+\b", content.lower())
        if w in se._ONNX_SKILL_VOCAB
    }
    if len(onnx_vocab_hits) >= 3:
        weak += 1
    cat = (category or "").lower().strip()
    if cat in ("lessons", "projects", "procedures", "howto", "how-to"):
        weak += 1
    elif cat in ("decisions", "sessions", "auto_save") or cat.startswith("session"):
        return False
    if strong < 1 and weak < 2:
        return False
    non_skill = sum(1 for p in se.NON_SKILL_PATTERNS if p.search(content))
    return not (non_skill > 0 and strong == 0)


def _make_fake_ort(score: float) -> tuple[types.ModuleType, list[dict]]:
    created: list[dict] = []

    class _SessionOptions:
        def __init__(self) -> None:
            self.log_severity_level = 0
            self.intra_op_num_threads = 0
            self.inter_op_num_threads = 0
            self.execution_mode = None
            self.enable_mem_pattern = False
            self.enable_cpu_mem_arena = True

    class _InferenceSession:
        def __init__(self, path: str, sess_options=None) -> None:
            created.append({"path": path, "opts": sess_options})

        def run(self, _outputs, _inputs):
            return [[[score]]]

    ort = types.ModuleType("onnxruntime")
    ort.SessionOptions = _SessionOptions  # type: ignore[attr-defined]
    ort.InferenceSession = _InferenceSession  # type: ignore[attr-defined]
    ort.ExecutionMode = types.SimpleNamespace(ORT_SEQUENTIAL="ORT_SEQUENTIAL")  # type: ignore[attr-defined]
    return ort, created


def _make_fake_tree_sitter(node_types: list[str]) -> tuple[types.ModuleType, types.ModuleType]:
    ts = types.ModuleType("tree_sitter")
    ts_md = types.ModuleType("tree_sitter_markdown")

    class _Node:
        def __init__(self, node_type: str, children=None) -> None:
            self.type = node_type
            self.children = children or []

    class _Tree:
        def __init__(self) -> None:
            self.root_node = _Node("document", [_Node(t) for t in node_types])

    class _Parser:
        def __init__(self, _lang) -> None:
            pass

        def parse(self, _data: bytes) -> _Tree:
            return _Tree()

    ts.Language = lambda lang: lang  # type: ignore[attr-defined]
    ts.Parser = _Parser  # type: ignore[attr-defined]
    ts_md.language = lambda: "markdown"  # type: ignore[attr-defined]
    return ts, ts_md


_PARITY_CASES: list[tuple[str, str]] = [
    ("", ""),
    ("short text", ""),
    ("Here is a command:\n```bash\ngit status\n```", ""),
    ("Here is a command:\n```BASH\ngit status\n```", "lessons"),
    ("## Decision\n```python\nprint('ok')\n```", ""),
    ("## Decision\n```python\nprint('ok')\n```", "decisions"),
    ("Follow these steps:\n1. Open terminal\n2. Run build\n3. Verify tests", ""),
    ("lowercase list should NOT trigger strong:\n1. first item\n2. second item", ""),
    ("lowercase list with weak verb:\n1. run this command later today\n2. another note", ""),
    ("Run shell command:\n  $ pytest -q eval/", ""),
    ("Escalate:\n  sudo systemctl restart nginx", ""),
    ("## Step 2: Configure runtime settings for worker pool", ""),
    ("### 1. Prepare environment variables before launch", ""),
    (
        "I went ahead and did the setup of the application, then run the docker container and deploy it to production.",
        "",
    ),
    (
        "I had a wonderful conversation with the team about photography and visual designs today.",
        "",
    ),
    (
        "We should configure the proxy server and add timeouts for upstream calls.",
        "lessons",
    ),
    (
        "We should configure the proxy server and add timeouts for upstream calls.",
        "projects",
    ),
    (
        "We should configure the proxy server and add timeouts for upstream calls.",
        "sessions",
    ),
    (
        "We should configure the proxy server and add timeouts for upstream calls.",
        "session-2026-01",
    ),
    (
        "We should configure the proxy server and add timeouts for upstream calls.",
        "auto_save",
    ),
    (
        "## Decision\nWe should configure the proxy server and add timeouts for upstream calls.",
        "lessons",
    ),
    (
        "## Summary\nWe should configure the proxy server and add timeouts for upstream calls.",
        "",
    ),
    (
        "## Why\nBecause we need to install the package and verify the output.",
        "",
    ),
    (
        "## What is this\n- **Action**: describe how to verify the cluster health",
        "",
    ),
    (
        "**Auto-save**: bash\n```bash\necho hello world\n```",
        "",
    ),
    (
        "# Auto-save: bash @ 2026-01-01\n```bash\necho hello world\n```",
        "",
    ),
    (
        "Tool result: ```bash\necho hello world\n```",
        "",
    ),
    (
        "About to execute: git status\n```bash\ngit status\n```",
        "",
    ),
    (
        "We should run_docker_deploy without spaces so word boundaries stay intact.",
        "lessons",
    ),
    (
        "Use setup-docker-deploy with hyphenated keywords in prose text here.",
        "lessons",
    ),
    (
        "Plain prose mentioning git and make without a third vocab keyword anywhere.",
        "lessons",
    ),
    (
        "Plain prose mentioning git, make, and build without weak verb matches.",
        "",
    ),
    (
        "Plain prose with ```customlang\nfoo: bar\n``` and nothing else inside.",
        "howto",
    ),
    (
        "## Install dependencies\n- **Step**: run the bootstrap script carefully",
        "",
    ),
    (
        "## Note\n- **Action**: configure the retry logic properly",
        "how-to",
    ),
    (
        "## Note\nHere is a sudo command:\nsudo apt update",
        "",
    ),
]


@pytest.mark.parametrize("content,category", _PARITY_CASES)
def test_is_skill_worthy_parity_with_reference(
    content: str, category: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "tree_sitter", None)
    monkeypatch.setitem(sys.modules, "tree_sitter_markdown", None)
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    assert se.is_skill_worthy(content, category) == _reference_is_skill_worthy(content, category)


def test_missing_optional_imports_cached_zero_repeat_lookups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    missing_names = ("tree_sitter", "tree_sitter_markdown", "onnxruntime")
    for name in missing_names:
        monkeypatch.delitem(sys.modules, name, raising=False)
    monkeypatch.setattr(se, "_MISSING_OPTIONAL_IMPORTS", frozenset())

    import_calls: list[str] = []
    find_spec_calls: list[str] = []
    orig_import_module = importlib.import_module
    orig_find_spec = importlib.util.find_spec

    def _counting_import(name: str, package: str | None = None):
        if name in missing_names:
            import_calls.append(name)
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return orig_import_module(name, package)

    def _counting_find_spec(name: str, package: str | None = None):
        find_spec_calls.append(name)
        return orig_find_spec(name, package)

    monkeypatch.setattr(importlib, "import_module", _counting_import)
    monkeypatch.setattr(importlib.util, "find_spec", _counting_find_spec)

    doc = (
        "I went ahead and did the setup of the application, then run the docker "
        "container and deploy it to production."
    )
    # First call populates _MISSING_OPTIONAL_IMPORTS (short-circuits markdown after tree_sitter fails).
    assert se.is_skill_worthy(doc) is True
    assert import_calls == ["tree_sitter", "onnxruntime"]
    assert find_spec_calls == []

    import_calls.clear()
    find_spec_calls.clear()

    # Subsequent 200 calls perform zero importlib.import_module / find_spec calls.
    for _ in range(200):
        assert se.is_skill_worthy(doc) is True
    assert import_calls == []
    assert find_spec_calls == []


def test_sys_modules_override_works_after_cached_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(sys.modules, "tree_sitter", raising=False)
    monkeypatch.delitem(sys.modules, "tree_sitter_markdown", raising=False)
    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)
    monkeypatch.setattr(se, "_MISSING_OPTIONAL_IMPORTS", frozenset())

    orig_import_module = importlib.import_module

    def _fail_optional(name: str, package: str | None = None):
        if name in ("tree_sitter", "tree_sitter_markdown", "onnxruntime"):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return orig_import_module(name, package)

    monkeypatch.setattr(importlib, "import_module", _fail_optional)

    # Trigger and cache missing imports first.
    assert se._is_skill_worthy_ast("plain text") is None
    assert se._is_skill_worthy_onnx("run docker deploy") is None
    assert "tree_sitter" in se._MISSING_OPTIONAL_IMPORTS
    assert "onnxruntime" in se._MISSING_OPTIONAL_IMPORTS

    # Injecting fake tree_sitter modules via sys.modules must succeed immediately.
    ts, ts_md = _make_fake_tree_sitter(["fenced_code_block"])
    monkeypatch.setitem(sys.modules, "tree_sitter", ts)
    monkeypatch.setitem(sys.modules, "tree_sitter_markdown", ts_md)
    assert se._is_skill_worthy_ast("any content here for ast check") is True

    # Injecting fake onnxruntime via sys.modules must also succeed immediately.
    se.reset_onnx_sessions()
    try:
        models_dir = tmp_path / "models"
        models_dir.mkdir()
        (models_dir / "skill_classifier_v1.onnx").write_bytes(b"fake")
        ort, created = _make_fake_ort(score=0.95)
        monkeypatch.setitem(sys.modules, "onnxruntime", ort)
        monkeypatch.setattr(se, "__file__", str(tmp_path / "skill_extractor.py"))
        assert se._is_skill_worthy_onnx("run docker deploy") is True
        assert len(created) == 1

        # Explicitly setting sys.modules[name] = None must behave as unavailable (ImportError).
        monkeypatch.setitem(sys.modules, "onnxruntime", None)
        assert se._is_skill_worthy_onnx("run docker deploy") is None
        monkeypatch.setitem(sys.modules, "tree_sitter_markdown", None)
        assert se._is_skill_worthy_ast("any content here for ast check") is None
    finally:
        se.reset_onnx_sessions()


def test_onnx_numpy_none_treated_as_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "skill_classifier_v1.onnx").write_bytes(b"fake")
    ort, _ = _make_fake_ort(score=0.99)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.setattr(se, "__file__", str(tmp_path / "skill_extractor.py"))
    assert se._is_skill_worthy_onnx("run docker deploy") is None


def test_import_optional_module_initializing_spec_waits_for_import_lock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mod_name = "_w6_e_fake_initializing_opt"
    monkeypatch.setattr(se, "_MISSING_OPTIONAL_IMPORTS", frozenset({mod_name}))

    half_init = types.ModuleType(mod_name)
    half_init.__spec__ = types.SimpleNamespace(_initializing=True)  # type: ignore[assignment]
    monkeypatch.setitem(sys.modules, mod_name, half_init)

    entered_import = threading.Event()
    release_init = threading.Event()
    import_calls: list[str] = []

    def _blocking_import(name: str, package: str | None = None):
        if name == mod_name:
            import_calls.append(name)
            entered_import.set()
            assert release_init.wait(timeout=5.0)
            return half_init
        raise AssertionError(f"Unexpected import: {name}")

    monkeypatch.setattr(importlib, "import_module", _blocking_import)

    result: list[object | None] = []
    worker = threading.Thread(
        target=lambda: result.append(se._import_optional_module(mod_name))
    )
    worker.start()
    try:
        assert entered_import.wait(timeout=5.0)
        # Simulate creator thread finishing exec_module before releasing import lock.
        half_init.ready = True  # type: ignore[attr-defined]
        half_init.__spec__._initializing = False  # type: ignore[union-attr]
        release_init.set()
        worker.join(timeout=5.0)
        assert not worker.is_alive()
    finally:
        release_init.set()
        worker.join(timeout=5.0)

    assert import_calls == [mod_name]
    assert result == [half_init]
    assert getattr(result[0], "ready", False) is True

    # MagicMock injected into sys.modules has truthy _initializing Mock, NOT literal True;
    # fast path must still return it without calling importlib.import_module.
    mock_mod = MagicMock()
    monkeypatch.setitem(sys.modules, mod_name, mock_mod)
    import_calls.clear()
    assert se._import_optional_module(mod_name) is mock_mod
    assert import_calls == []


def test_transitive_sys_modules_none_does_not_poison_outer_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delitem(sys.modules, "onnxruntime", raising=False)
    monkeypatch.setitem(sys.modules, "numpy", None)
    monkeypatch.setattr(se, "_MISSING_OPTIONAL_IMPORTS", frozenset())

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    (models_dir / "skill_classifier_v1.onnx").write_bytes(b"fake")
    monkeypatch.setattr(se, "__file__", str(tmp_path / "skill_extractor.py"))

    ort, created = _make_fake_ort(score=0.95)
    numpy_fake = types.ModuleType("numpy")
    numpy_fake.int64 = int  # type: ignore[attr-defined]
    numpy_fake.array = lambda data, dtype=None: data  # type: ignore[attr-defined]
    import_calls: list[str] = []

    def _transitive_import(name: str, package: str | None = None):
        import_calls.append(name)
        if name == "onnxruntime":
            if sys.modules.get("numpy", se._MISSING_MODULE) is None:
                raise ModuleNotFoundError(
                    "import of numpy halted; None in sys.modules", name="numpy"
                )
            return ort
        raise AssertionError(f"Unexpected import: {name}")

    monkeypatch.setattr(importlib, "import_module", _transitive_import)

    se.reset_onnx_sessions()
    try:
        # Fails transitively because sys.modules["numpy"] is None.
        assert se._is_skill_worthy_onnx("run docker deploy") is None
        assert import_calls == ["onnxruntime"]
        assert "onnxruntime" not in se._MISSING_OPTIONAL_IMPORTS
        assert isinstance(se._MISSING_OPTIONAL_IMPORTS, frozenset)

        # After teardown restores numpy, onnxruntime must still be importable without poisoning.
        monkeypatch.setitem(sys.modules, "numpy", numpy_fake)
        import_calls.clear()
        assert se._is_skill_worthy_onnx("run docker deploy") is True
        assert import_calls == ["onnxruntime"]
        assert len(created) == 1
    finally:
        se.reset_onnx_sessions()


def test_partial_pair_misses_cached_zero_repeat_lookups(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    ts, _ = _make_fake_tree_sitter(["fenced_code_block"])
    ort, _ = _make_fake_ort(score=0.95)
    monkeypatch.setitem(sys.modules, "tree_sitter", ts)
    monkeypatch.delitem(sys.modules, "tree_sitter_markdown", raising=False)
    monkeypatch.setitem(sys.modules, "onnxruntime", ort)
    monkeypatch.delitem(sys.modules, "numpy", raising=False)
    monkeypatch.setattr(se, "_MISSING_OPTIONAL_IMPORTS", frozenset())
    monkeypatch.setattr(se, "__file__", str(tmp_path / "skill_extractor.py"))

    import_calls: list[str] = []
    find_spec_calls: list[str] = []
    orig_find_spec = importlib.util.find_spec

    def _counting_import(name: str, package: str | None = None):
        import_calls.append(name)
        raise ModuleNotFoundError(f"No module named {name!r}", name=name)

    def _counting_find_spec(name: str, package: str | None = None):
        find_spec_calls.append(name)
        return orig_find_spec(name, package)

    monkeypatch.setattr(importlib, "import_module", _counting_import)
    monkeypatch.setattr(importlib.util, "find_spec", _counting_find_spec)

    # First calls populate immutable frozenset for the missing second member of each pair.
    assert se._is_skill_worthy_ast("```bash\ngit status\n```") is None
    assert se._is_skill_worthy_onnx("run docker deploy") is None
    assert import_calls == ["tree_sitter_markdown", "numpy"]
    assert find_spec_calls == []
    assert isinstance(se._MISSING_OPTIONAL_IMPORTS, frozenset)
    assert se._MISSING_OPTIONAL_IMPORTS == frozenset({"tree_sitter_markdown", "numpy"})

    import_calls.clear()
    find_spec_calls.clear()

    # Subsequent calls perform zero importlib.import_module / find_spec calls.
    for _ in range(200):
        assert se._is_skill_worthy_ast("```bash\ngit status\n```") is None
        assert se._is_skill_worthy_onnx("run docker deploy") is None
    assert import_calls == []
    assert find_spec_calls == []


def test_compile_combined_pattern_forwards_ascii_and_verbose() -> None:
    ascii_pat = re.compile(r"^\w+$", re.ASCII)
    verbose_pat = re.compile(
        r"""
        ^foo   # prefix token
        _bar$  # suffix token without trailing newline""",
        re.VERBOSE,
    )
    combo_pat = re.compile(
        r"^baz  # keyword" + "\n" + r"\d+$",
        re.ASCII | re.IGNORECASE | re.VERBOSE,
    )
    combined = se._compile_combined_pattern([ascii_pat, verbose_pat, combo_pat])

    assert combined.search("hello_123") is not None
    assert combined.search("café") is None
    assert combined.search("foo_bar") is not None
    assert combined.search("foo _bar") is None
    assert combined.search("BAZ42") is not None
    assert combined.search("BAZ 42") is None
    assert combined.search("BAZ٤٢") is None  # Arabic-Indic digits rejected under re.ASCII
