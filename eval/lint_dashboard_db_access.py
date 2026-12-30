#!/usr/bin/env python3
"""Strict Wave 4 dashboard security & DB-access lint gate.

Scans dashboard.py, all dashboard/*.py (recursively), and ALL AST blocks
including ast.ExceptHandler bodies. Catches:
  - DB_DIRECT_ACCESS: sqlite3.connect, open_db, connection_pool.*,
    sqlite_write_queue.*, get_conn, query, try_count, table, search_memories,
    record_ctr_feedback_db, _get_db — including local/module aliasing.
  - TOML_DIRECT_WRITE: direct memory.toml write_text/write_bytes/open(..., 'w').
  - API_QUERY_ENDPOINT: /api/v1/query literals and evasion forms ('+' concat,
    '%', '.format()', f-strings, variable assembly, JS template literals).
  - XSS_UNESCAPED_ST_HTML: unescaped dynamic interpolation in st.html(...).
  - XSS_DOM_SINK: innerHTML, outerHTML, dangerouslySetInnerHTML.
  - XSS_INLINE_HANDLER: inline on*= HTML event handlers (onclick=, onerror=...).
  - JS_CODE_EXEC: eval( and new Function( (Python AST or JS string literals).
  - HARDCODED_SECRET: sk-, sk-ant-, AKIA, and hardcoded Bearer token literals.

Supports a strictly frozen, exact (file, line, rule, fingerprint) baseline
(`eval/lint_dashboard_baseline.json`) for untouched Wave 5 read-only/UI debt.
Wildcards and P0/mutation/secret/code-exec entries in the baseline are rejected.
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import re
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_BASELINE = ROOT / "eval" / "lint_dashboard_baseline.json"
API_CLIENT_PATH = (ROOT / "dashboard" / "api_client.py").resolve()

# Only these exact definitions inside the REAL repo dashboard/api_client.py
# may touch SQLite or the legacy /api/v1/query wrapper. No other file gets
# any exemption, and even api_client.py gets NO exemption for XSS, secrets,
# TOML writes, code-exec, or /api/v1/query evasion.
API_CLIENT_EXEMPT_FUNCS = frozenset({
    "_get_db",
    "_query_api",
    "_try_count_api",
    "_table_exists_api",
    "_list_column_api",
    "_get_conn_api",
    "_list_column",
})

API_CLIENT_EXEMPT_CLASS_METHODS = frozenset({
    "query",
    "list_memories",
    "get_memory",
    "search_memories",
    "kg_nodes",
    "kg_edges",
})

FORBIDDEN_MODULES = frozenset({
    "sqlite3",
    "connection_pool",
    "sqlite_write_queue",
})

FORBIDDEN_FUNCS = frozenset({
    "_get_db",
    "open_db",
    "get_conn",
    "query",
    "try_count",
    "table",
    "search_memories",
    "record_ctr_feedback_db",
})

FORBIDDEN_QUALIFIED_CALLS = frozenset({
    "sqlite3.connect",
})

# Rules that may NEVER appear in the frozen baseline.
NON_BASELINABLE_RULES = frozenset({
    "API_QUERY_ENDPOINT",
    "HARDCODED_SECRET",
    "JS_CODE_EXEC",
    "XSS_DOM_SINK",
    "XSS_INLINE_HANDLER",
})

# Files that may NEVER have baseline entries (Wave 4 remediated files).
NON_BASELINABLE_FILES = frozenset({
    "dashboard/api_client.py",
    "dashboard/tab_compliance.py",
    "dashboard/tab_coordination.py",
    "dashboard/tab_operations.py",
})

_SAFE_ESCAPE_FUNCS = frozenset({
    "escape",
    "_esc",
    "_escape_html",
    "html_escape",
})

_NUMERIC_FORMAT_SPEC_RE = re.compile(r"^[<>^=]?[+-]?[0-9]*[,]?(\.[0-9]+)?[bcdoxXeEfFgGn%]$")
_DOM_SINK_RE = re.compile(r"\b(?:innerHTML|outerHTML|dangerouslySetInnerHTML)\b", re.IGNORECASE)
_INLINE_HANDLER_RE = re.compile(r"<[^>\n]*\bon[a-z]+\s*=", re.IGNORECASE)
_JS_EXEC_RE = re.compile(r"\bnew\s+Function\s*\(|\beval\s*\(")
_TEMPLATE_QUERY_RE = re.compile(r"`[^`]*/api/v1/(?:\$\{[^}]*\}|query)[^`]*`", re.IGNORECASE)
_SECRET_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("sk-ant token", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{6,}")),
    ("sk- token", re.compile(r"\bsk-[A-Za-z0-9_-]{12,}")),
    ("AWS AKIA key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("hardcoded Bearer token", re.compile(r"\bBearer\s+[A-Za-z0-9._\-+/=]{16,}")),
]
_WILDCARD_RE = re.compile(r"[*?\[\]]")
_QUERY_PATH_RE = re.compile(r"/api/v1/query(?![A-Za-z0-9_])", re.IGNORECASE)
_WRITE_MODE_RE = re.compile(r"[wax+]")
_DYNAMIC_API_PREFIX = "/api/v1/"


@dataclass(frozen=True)
class Finding:
    file: str
    line: int
    rule: str
    message: str
    fingerprint: str

    def format(self) -> str:
        return f"{self.file}:{self.line} [{self.rule}] {self.message}"


def _line_fingerprint(lines: list[str], lineno: int) -> str:
    raw = lines[lineno - 1].strip() if 1 <= lineno <= len(lines) else ""
    return hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:12]


def _rel_path(path: Path) -> str:
    resolved = path.resolve()
    try:
        return resolved.relative_to(ROOT.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _is_real_api_client(path: Path) -> bool:
    return path.resolve() == API_CLIENT_PATH


def _is_in_api_client_exempt_scope(
    is_api_client: bool,
    func_stack: list[str],
    class_stack: list[str],
) -> bool:
    if not is_api_client or not func_stack:
        return False
    current = func_stack[-1]
    if class_stack == ["ApiClient"] and current in API_CLIENT_EXEMPT_CLASS_METHODS:
        return True
    if not class_stack and current in API_CLIENT_EXEMPT_FUNCS:
        return True
    return False


def _attr_chain(node: ast.AST) -> str | None:
    parts: list[str] = []
    cur = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if isinstance(cur, ast.Name):
        parts.append(cur.id)
        return ".".join(reversed(parts))
    return None


def _is_escape_call(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if isinstance(func, ast.Name) and func.id in _SAFE_ESCAPE_FUNCS:
        return True
    if isinstance(func, ast.Attribute) and func.attr in _SAFE_ESCAPE_FUNCS:
        return True
    return False


def _is_safe_html_expr(node: ast.AST) -> bool:
    """Return True only if an expression interpolated into st.html() is proven safe."""
    if isinstance(node, ast.Constant):
        return True
    if _is_escape_call(node):
        return True
    if isinstance(node, ast.IfExp):
        return _is_safe_html_expr(node.body) and _is_safe_html_expr(node.orelse)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _is_safe_html_expr(node.left) and _is_safe_html_expr(node.right)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        if not (isinstance(node.left, ast.Constant) and isinstance(node.left.value, str)):
            return False
        if isinstance(node.right, ast.Tuple):
            return all(_is_safe_html_expr(elt) for elt in node.right.elts)
        return _is_safe_html_expr(node.right)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "format":
        if not (isinstance(node.func.value, ast.Constant) and isinstance(node.func.value.value, str)):
            return False
        return (
            all(_is_safe_html_expr(a) for a in node.args)
            and all(_is_safe_html_expr(kw.value) for kw in node.keywords)
        )
    if isinstance(node, ast.JoinedStr):
        for val in node.values:
            if isinstance(val, ast.Constant):
                continue
            if isinstance(val, ast.FormattedValue):
                if isinstance(val.format_spec, ast.JoinedStr) and len(val.format_spec.values) == 1:
                    spec_node = val.format_spec.values[0]
                    if (
                        isinstance(spec_node, ast.Constant)
                        and isinstance(spec_node.value, str)
                        and _NUMERIC_FORMAT_SPEC_RE.match(spec_node.value)
                    ):
                        continue
                if _is_safe_html_expr(val.value):
                    continue
                return False
            return False
        return True
    return False


def _fold_str(node: ast.AST, str_env: dict[str, str], depth: int = 0) -> str | None:
    """Fold constant and locally-assigned string expressions to catch evasions."""
    if depth > 8:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return str_env.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _fold_str(node.left, str_env, depth + 1)
        right = _fold_str(node.right, str_env, depth + 1)
        if left is not None and right is not None:
            return left + right
        return None
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
        fmt = _fold_str(node.left, str_env, depth + 1)
        if fmt is None:
            return None
        try:
            if isinstance(node.right, ast.Tuple):
                args = tuple(_fold_str(e, str_env, depth + 1) for e in node.right.elts)
                if any(a is None for a in args):
                    return None
                return fmt % args
            arg = _fold_str(node.right, str_env, depth + 1)
            if arg is None:
                return None
            return fmt % arg
        except (TypeError, ValueError):
            return None
    if isinstance(node, ast.JoinedStr):
        parts: list[str] = []
        for val in node.values:
            if isinstance(val, ast.Constant) and isinstance(val.value, str):
                parts.append(val.value)
            elif isinstance(val, ast.FormattedValue):
                folded = _fold_str(val.value, str_env, depth + 1)
                if folded is None:
                    return None
                parts.append(folded)
            else:
                return None
        return "".join(parts)
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        attr = node.func.attr
        if attr == "format":
            tmpl = _fold_str(node.func.value, str_env, depth + 1)
            if tmpl is None:
                return None
            pargs = [_fold_str(a, str_env, depth + 1) for a in node.args]
            if any(a is None for a in pargs):
                return None
            kwargs: dict[str, str] = {}
            for kw in node.keywords:
                if kw.arg is None:
                    return None
                fv = _fold_str(kw.value, str_env, depth + 1)
                if fv is None:
                    return None
                kwargs[kw.arg] = fv
            try:
                return tmpl.format(*pargs, **kwargs)
            except (IndexError, KeyError, ValueError):
                return None
        if attr == "join" and len(node.args) == 1 and isinstance(node.args[0], (ast.List, ast.Tuple)):
            sep = _fold_str(node.func.value, str_env, depth + 1)
            if sep is None:
                return None
            elts = [_fold_str(e, str_env, depth + 1) for e in node.args[0].elts]
            if any(e is None for e in elts):
                return None
            return sep.join(e for e in elts if e is not None)
    return None


def _expr_references_toml(node: ast.AST, toml_vars: set[str], str_env: dict[str, str]) -> bool:
    folded = _fold_str(node, str_env)
    if folded and "memory.toml" in folded.lower():
        return True
    for child in ast.walk(node):
        if isinstance(child, ast.Constant) and isinstance(child.value, str):
            if "memory.toml" in child.value.lower():
                return True
        if isinstance(child, ast.Name) and child.id in toml_vars:
            return True
    return False


class DashboardSecurityScanner:
    """AST + constant-folding + regex scanner for a single Python file."""

    def __init__(self, path: Path, source: str) -> None:
        self.path = path
        self.rel = _rel_path(path)
        self.lines = source.splitlines()
        self.is_api_client = _is_real_api_client(path)
        self.findings: list[Finding] = []
        self._seen: set[tuple[int, str, str]] = set()
        self._docstring_lines: set[int] = set()

        self.module_aliases: dict[str, str] = {}
        self.func_aliases: dict[str, str] = {}
        self.str_env: dict[str, str] = {}
        self.toml_vars: set[str] = set()
        self.st_html_aliases: set[str] = set()

    def _add(self, lineno: int, rule: str, message: str) -> None:
        ln = max(1, int(lineno or 1))
        key = (ln, rule, message)
        if key in self._seen:
            return
        self._seen.add(key)
        self.findings.append(
            Finding(
                file=self.rel,
                line=ln,
                rule=rule,
                message=message,
                fingerprint=_line_fingerprint(self.lines, ln),
            )
        )

    def _collect_docstring_lines(self, tree: ast.AST) -> None:
        for node in ast.walk(tree):
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.body and isinstance(node.body[0], ast.Expr):
                    val = node.body[0].value
                    if isinstance(val, ast.Constant) and isinstance(val.value, str):
                        for ln in range(val.lineno, (val.end_lineno or val.lineno) + 1):
                            self._docstring_lines.add(ln)

    def scan(self, tree: ast.AST) -> list[Finding]:
        self._collect_docstring_lines(tree)
        self._walk_node(tree, func_stack=[], class_stack=[])
        return self.findings

    def _record_import(self, node: ast.Import) -> None:
        for alias in node.names:
            mod_name = alias.name
            bound = alias.asname or mod_name.split(".")[0]
            tail = mod_name.split(".")[-1]
            if mod_name == "sqlite3" or tail in FORBIDDEN_MODULES:
                self.module_aliases[bound] = tail if tail in FORBIDDEN_MODULES else "sqlite3"

    def _record_import_from(self, node: ast.ImportFrom) -> None:
        mod = node.module or ""
        for alias in node.names:
            orig = alias.name
            bound = alias.asname or orig
            if mod == "sqlite3" and orig == "connect":
                self.func_aliases[bound] = "sqlite3.connect"
            elif orig in FORBIDDEN_MODULES:
                self.module_aliases[bound] = orig
            elif orig in FORBIDDEN_FUNCS:
                self.func_aliases[bound] = orig
            elif mod.endswith("streamlit") and orig == "html":
                self.st_html_aliases.add(bound)

    def _record_assign(self, target: ast.AST, value: ast.AST) -> None:
        # Handle tuple/list unpacking: fn, _ = sqlite3.connect, 1
        if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (ast.Tuple, ast.List)):
            for tgt_elt, val_elt in zip(target.elts, value.elts):
                self._record_assign(tgt_elt, val_elt)
            return
        if not isinstance(target, ast.Name):
            return
        name = target.id

        folded = _fold_str(value, self.str_env)
        if folded is not None:
            self.str_env[name] = folded
            if "memory.toml" in folded.lower():
                self.toml_vars.add(name)
        elif _expr_references_toml(value, self.toml_vars, self.str_env):
            self.toml_vars.add(name)

        if isinstance(value, ast.Call) and isinstance(value.func, ast.Name) and value.func.id == "__import__" and value.args:
            mod_name = _fold_str(value.args[0], self.str_env)
            if mod_name and mod_name.split(".")[-1] in FORBIDDEN_MODULES:
                self.module_aliases[name] = mod_name.split(".")[-1]
                return

        chain = _attr_chain(value)
        if chain:
            parts = chain.split(".")
            root_mod = self.module_aliases.get(parts[0], parts[0])
            resolved = ".".join([root_mod, *parts[1:]])
            if resolved in FORBIDDEN_MODULES:
                self.module_aliases[name] = resolved
            elif resolved in FORBIDDEN_QUALIFIED_CALLS or resolved in FORBIDDEN_FUNCS:
                self.func_aliases[name] = resolved
            elif resolved in self.func_aliases:
                self.func_aliases[name] = self.func_aliases[resolved]
            elif len(parts) == 2 and parts[0] in self.module_aliases:
                self.func_aliases[name] = f"{self.module_aliases[parts[0]]}.{parts[1]}"
            elif resolved == "st.html" or resolved == "streamlit.html":
                self.st_html_aliases.add(name)
            elif resolved in self.st_html_aliases:
                self.st_html_aliases.add(name)

    def _walk_node(
        self,
        node: ast.AST,
        func_stack: list[str],
        class_stack: list[str],
    ) -> None:
        if isinstance(node, ast.Import):
            self._record_import(node)
            return
        if isinstance(node, ast.ImportFrom):
            self._record_import_from(node)
            return
        if isinstance(node, ast.ClassDef):
            new_classes = [*class_stack, node.name]
            for child in node.body:
                self._walk_node(child, func_stack, new_classes)
            return
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            new_funcs = [*func_stack, node.name]
            for default in node.args.defaults + [d for d in node.args.kw_defaults if d is not None]:
                self._check_expr(default, func_stack, class_stack)
            for child in node.body:
                self._walk_node(child, new_funcs, class_stack)
            return
        if isinstance(node, ast.Assign):
            self._check_expr(node.value, func_stack, class_stack)
            for tgt in node.targets:
                self._record_assign(tgt, node.value)
            return
        if isinstance(node, ast.AnnAssign):
            if node.value is not None:
                self._check_expr(node.value, func_stack, class_stack)
                self._record_assign(node.target, node.value)
            return
        if isinstance(node, ast.Try):
            for child in node.body:
                self._walk_node(child, func_stack, class_stack)
            # Explicitly recurse into every ast.ExceptHandler body.
            for handler in node.handlers:
                for child in handler.body:
                    self._walk_node(child, func_stack, class_stack)
            for child in node.orelse:
                self._walk_node(child, func_stack, class_stack)
            for child in node.finalbody:
                self._walk_node(child, func_stack, class_stack)
            return
        if isinstance(node, ast.stmt) and not isinstance(node, ast.Module):
            for _field_name, field_val in ast.iter_fields(node):
                if isinstance(field_val, list):
                    for item in field_val:
                        if isinstance(item, ast.stmt):
                            self._walk_node(item, func_stack, class_stack)
                        elif isinstance(item, ast.AST):
                            self._check_expr(item, func_stack, class_stack)
                elif isinstance(field_val, ast.stmt):
                    self._walk_node(field_val, func_stack, class_stack)
                elif isinstance(field_val, ast.AST):
                    self._check_expr(field_val, func_stack, class_stack)
            return
        for child in ast.iter_child_nodes(node):
            self._walk_node(child, func_stack, class_stack)

    def _check_expr(
        self,
        expr: ast.AST,
        func_stack: list[str],
        class_stack: list[str],
    ) -> None:
        in_api_exempt = _is_in_api_client_exempt_scope(self.is_api_client, func_stack, class_stack)

        for node in ast.walk(expr):
            if isinstance(node, ast.NamedExpr):
                self._record_assign(node.target, node.value)
            elif isinstance(node, ast.Attribute) and not in_api_exempt:
                _benign_db_attrs = frozenset({
                    "Row", "Error", "OperationalError", "IntegrityError",
                    "DatabaseError", "ProgrammingError", "Connection", "Cursor",
                })
                chain = _attr_chain(node)
                if chain and node.attr not in _benign_db_attrs:
                    root_tok = chain.split(".")[0]
                    root_mod = self.module_aliases.get(root_tok, root_tok)
                    if root_mod in FORBIDDEN_MODULES and root_tok in self.module_aliases:
                        self._add(
                            getattr(node, "lineno", 1),
                            "DB_DIRECT_ACCESS",
                            f"direct DB module attribute reference `{chain}` ({root_mod})",
                        )
            if isinstance(node, ast.Call):
                self._check_call(node, in_api_exempt)
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                self._check_string_literal(node, node.value, in_api_exempt)
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
                self._check_dynamic_api_concat(node)
                folded = _fold_str(node, self.str_env)
                if folded and _QUERY_PATH_RE.search(folded):
                    self._add(
                        node.lineno,
                        "API_QUERY_ENDPOINT",
                        f"obfuscated /api/v1/query via concatenation ({folded!r})",
                    )
            elif isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mod):
                folded = _fold_str(node, self.str_env)
                if folded and _QUERY_PATH_RE.search(folded):
                    self._add(
                        node.lineno,
                        "API_QUERY_ENDPOINT",
                        f"obfuscated /api/v1/query via % formatting ({folded!r})",
                    )
            elif isinstance(node, ast.JoinedStr):
                self._check_fstring(node)

    def _check_dynamic_api_concat(self, node: ast.BinOp) -> None:
        left = _fold_str(node.left, self.str_env)
        if left and left.rstrip().lower().endswith(_DYNAMIC_API_PREFIX):
            right = _fold_str(node.right, self.str_env)
            if right is None or right.lower().startswith("query"):
                self._add(
                    node.lineno,
                    "API_QUERY_ENDPOINT",
                    "dynamic endpoint concatenation onto '/api/v1/'",
                )

    def _check_fstring(self, node: ast.JoinedStr) -> None:
        # Scan placeholder-joined f-string text for XSS/JS sinks split across FormattedValue boundaries (P1 #12)
        if node.lineno not in self._docstring_lines:
            skel_parts: list[str] = []
            for part in node.values:
                if isinstance(part, ast.Constant) and isinstance(part.value, str):
                    skel_parts.append(part.value)
                elif isinstance(part, ast.FormattedValue):
                    skel_parts.append("_EXPR_")
            skeleton = "".join(skel_parts)
            if _DOM_SINK_RE.search(skeleton):
                self._add(node.lineno, "XSS_DOM_SINK", "forbidden DOM sink in f-string (innerHTML/outerHTML/dangerouslySetInnerHTML)")
            if _INLINE_HANDLER_RE.search(skeleton):
                self._add(node.lineno, "XSS_INLINE_HANDLER", "inline HTML event handler (on*=) in split f-string")
            if _JS_EXEC_RE.search(skeleton):
                self._add(node.lineno, "JS_CODE_EXEC", "forbidden JS/dynamic code execution in f-string (eval/new Function)")

        folded = _fold_str(node, self.str_env)
        if folded and _QUERY_PATH_RE.search(folded):
            self._add(
                node.lineno,
                "API_QUERY_ENDPOINT",
                f"obfuscated /api/v1/query via f-string ({folded!r})",
            )
            return
        for idx, part in enumerate(node.values[:-1]):
            if (
                isinstance(part, ast.Constant)
                and isinstance(part.value, str)
                and part.value.lower().endswith(_DYNAMIC_API_PREFIX)
                and isinstance(node.values[idx + 1], ast.FormattedValue)
            ):
                target_val = node.values[idx + 1].value
                resolved = _fold_str(target_val, self.str_env)
                if resolved is None or resolved.lower().startswith("query"):
                    self._add(
                        node.lineno,
                        "API_QUERY_ENDPOINT",
                        "dynamic f-string assembly onto '/api/v1/'",
                    )

    def _check_string_literal(self, node: ast.Constant, val: str, in_api_exempt: bool) -> None:
        lineno = getattr(node, "lineno", 1)
        if lineno in self._docstring_lines:
            return

        if not in_api_exempt and _QUERY_PATH_RE.search(val):
            self._add(lineno, "API_QUERY_ENDPOINT", "direct /api/v1/query endpoint reference")

        if _TEMPLATE_QUERY_RE.search(val):
            self._add(lineno, "API_QUERY_ENDPOINT", "JS/HTML template literal /api/v1/${...} evasion")

        if _DOM_SINK_RE.search(val):
            self._add(lineno, "XSS_DOM_SINK", "forbidden DOM sink (innerHTML/outerHTML/dangerouslySetInnerHTML)")

        if _INLINE_HANDLER_RE.search(val):
            self._add(lineno, "XSS_INLINE_HANDLER", "inline HTML event handler (on*=)")

        if _JS_EXEC_RE.search(val):
            self._add(lineno, "JS_CODE_EXEC", "forbidden JS/dynamic code execution (eval/new Function)")

        for label, pat in _SECRET_PATTERNS:
            if pat.search(val):
                self._add(lineno, "HARDCODED_SECRET", f"hardcoded secret literal ({label})")

    def _check_call(self, call: ast.Call, in_api_exempt: bool) -> None:
        lineno = getattr(call, "lineno", 1)
        func = call.func

        if isinstance(func, ast.Attribute) and func.attr in ("format", "join"):
            folded = _fold_str(call, self.str_env)
            if folded and _QUERY_PATH_RE.search(folded):
                self._add(
                    lineno,
                    "API_QUERY_ENDPOINT",
                    f"obfuscated /api/v1/query via .{func.attr}() ({folded!r})",
                )

        if isinstance(func, ast.Name) and func.id in ("eval", "exec"):
            self._add(lineno, "JS_CODE_EXEC", f"forbidden `{func.id}(...)` call")

        if isinstance(func, ast.Name) and func.id == "__import__" and call.args:
            mod_name = _fold_str(call.args[0], self.str_env)
            if mod_name and mod_name.split(".")[-1] in FORBIDDEN_MODULES and not in_api_exempt:
                self._add(
                    lineno,
                    "DB_DIRECT_ACCESS",
                    f"dynamic __import__({mod_name!r}) forbidden DB module access",
                )

        if isinstance(func, ast.Name) and func.id == "getattr" and len(call.args) >= 2:
            target = call.args[0]
            attr_node = call.args[1]
            if isinstance(target, ast.Name):
                resolved_mod = self.module_aliases.get(target.id, target.id)
                attr_name = _fold_str(attr_node, self.str_env)
                if resolved_mod in FORBIDDEN_MODULES and attr_name:
                    self._add(
                        lineno,
                        "DB_DIRECT_ACCESS",
                        f"aliased getattr({resolved_mod}, {attr_name!r}) access",
                    )

        is_st_html = (
            (isinstance(func, ast.Attribute) and func.attr == "html" and _attr_chain(func.value) in ("st", "streamlit"))
            or (isinstance(func, ast.Name) and func.id in self.st_html_aliases)
        )
        if is_st_html:
            html_arg = call.args[0] if call.args else None
            if html_arg is None:
                for kw in call.keywords:
                    if kw.arg == "body":
                        html_arg = kw.value
                        break
            if html_arg is not None and not _is_safe_html_expr(html_arg):
                self._add(
                    lineno,
                    "XSS_UNESCAPED_ST_HTML",
                    "unescaped dynamic interpolation in st.html(...) (wrap values with html.escape)",
                )

        if isinstance(func, ast.Attribute) and func.attr in ("write_text", "write_bytes"):
            if _expr_references_toml(func.value, self.toml_vars, self.str_env):
                self._add(lineno, "TOML_DIRECT_WRITE", f"direct memory.toml write via .{func.attr}()")
        if isinstance(func, ast.Attribute) and func.attr == "open":
            mode_arg = None
            if call.args:
                mode_arg = _fold_str(call.args[0], self.str_env)
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_arg = _fold_str(kw.value, self.str_env)
            if mode_arg and _WRITE_MODE_RE.search(mode_arg):
                if _expr_references_toml(func.value, self.toml_vars, self.str_env):
                    self._add(lineno, "TOML_DIRECT_WRITE", f"direct memory.toml write via .open({mode_arg!r})")
        if isinstance(func, ast.Name) and func.id == "open" and call.args:
            mode_arg = None
            if len(call.args) >= 2:
                mode_arg = _fold_str(call.args[1], self.str_env)
            for kw in call.keywords:
                if kw.arg == "mode":
                    mode_arg = _fold_str(kw.value, self.str_env)
            if mode_arg and _WRITE_MODE_RE.search(mode_arg):
                if _expr_references_toml(call.args[0], self.toml_vars, self.str_env):
                    self._add(lineno, "TOML_DIRECT_WRITE", f"direct memory.toml write via open(..., {mode_arg!r})")

        if in_api_exempt:
            return

        # Catch walrus and container-indexed calls: (fn := sqlite3.connect)(db), [sqlite3.connect][0](db)
        if isinstance(func, ast.NamedExpr):
            self._record_assign(func.target, func.value)
            inner_chain = _attr_chain(func.value)
            if inner_chain:
                parts = inner_chain.split(".")
                if self.module_aliases.get(parts[0], parts[0]) in FORBIDDEN_MODULES or parts[0] in FORBIDDEN_FUNCS:
                    self._add(lineno, "DB_DIRECT_ACCESS", f"walrus-aliased direct DB call `{inner_chain}(...)`")
        elif isinstance(func, ast.Subscript) and isinstance(func.value, (ast.List, ast.Tuple, ast.Dict)):
            candidates = (
                list(func.value.elts)
                if isinstance(func.value, (ast.List, ast.Tuple))
                else [v for v in func.value.values if v is not None]
            )
            for cand in candidates:
                c_chain = _attr_chain(cand)
                if c_chain:
                    parts = c_chain.split(".")
                    if self.module_aliases.get(parts[0], parts[0]) in FORBIDDEN_MODULES or parts[0] in FORBIDDEN_FUNCS:
                        self._add(lineno, "DB_DIRECT_ACCESS", f"container-indexed direct DB call `{c_chain}(...)`")
                        break
        elif (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Call)
            and isinstance(func.value.func, ast.Name)
            and func.value.func.id == "__import__"
            and func.value.args
        ):
            mod_name = _fold_str(func.value.args[0], self.str_env)
            if mod_name and mod_name.split(".")[-1] in FORBIDDEN_MODULES:
                self._add(lineno, "DB_DIRECT_ACCESS", f"dynamic __import__({mod_name!r}).{func.attr}(...) call")

        chain = _attr_chain(func)
        if isinstance(func, ast.Name):
            name = func.id
            if name in self.func_aliases:
                self._add(
                    lineno,
                    "DB_DIRECT_ACCESS",
                    f"aliased direct DB access `{name}(...)` -> `{self.func_aliases[name]}`",
                )
            elif name in FORBIDDEN_FUNCS:
                self._add(lineno, "DB_DIRECT_ACCESS", f"direct DB access `{name}(...)`")
        elif isinstance(func, ast.Attribute) and chain:
            parts = chain.split(".")
            root_resolved = self.module_aliases.get(parts[0], parts[0])
            attr = func.attr
            if root_resolved in FORBIDDEN_MODULES:
                self._add(
                    lineno,
                    "DB_DIRECT_ACCESS",
                    f"direct DB access `{chain}(...)` ({root_resolved}.{attr})",
                )
            elif attr in FORBIDDEN_FUNCS:
                self._add(lineno, "DB_DIRECT_ACCESS", f"direct DB access `{chain}(...)`")


def scan_file(path: Path) -> list[Finding]:
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(path))
    return DashboardSecurityScanner(path, source).scan(tree)


def _load_baseline(baseline_path: Path) -> tuple[set[tuple[str, int, str, str]], list[str]]:
    errors: list[str] = []
    entries: set[tuple[str, int, str, str]] = set()
    if not baseline_path.exists():
        return entries, errors
    try:
        raw = json.loads(baseline_path.read_text(encoding="utf-8"))
    except Exception as exc:
        return entries, [f"baseline parse error in {baseline_path}: {exc}"]
    if not isinstance(raw, dict) or not isinstance(raw.get("entries"), list):
        return entries, [f"baseline invalid schema in {baseline_path}: expected dict with 'entries' list"]
    for idx, item in enumerate(raw["entries"]):
        if not isinstance(item, dict):
            errors.append(f"baseline entry #{idx} is not an object")
            continue
        fpath = item.get("file")
        line = item.get("line")
        rule = item.get("rule")
        fp = item.get("fingerprint")
        if not isinstance(fpath, str) or not fpath or _WILDCARD_RE.search(fpath):
            errors.append(f"baseline entry #{idx} has invalid or wildcard file: {fpath!r}")
            continue
        if isinstance(line, bool) or not isinstance(line, int) or line < 1:
            errors.append(f"baseline entry #{idx} has invalid line: {line!r}")
            continue
        if not isinstance(rule, str) or not rule or _WILDCARD_RE.search(rule):
            errors.append(f"baseline entry #{idx} has invalid or wildcard rule: {rule!r}")
            continue
        if not isinstance(fp, str) or len(fp) != 12 or _WILDCARD_RE.search(fp):
            errors.append(f"baseline entry #{idx} has invalid fingerprint: {fp!r}")
            continue
        if fpath in NON_BASELINABLE_FILES:
            errors.append(f"baseline entry #{idx} forbidden file: {fpath}")
            continue
        if rule in NON_BASELINABLE_RULES:
            errors.append(f"baseline entry #{idx} forbidden rule in baseline: {rule}")
            continue
        entries.add((fpath, line, rule, fp))
    return entries, errors


def _discover_targets(cli_paths: list[str] | None) -> list[Path]:
    if cli_paths:
        files: list[Path] = []
        for raw in cli_paths:
            p = Path(raw)
            if p.is_dir():
                files.extend(sorted(p.rglob("*.py")))
            elif p.is_file():
                files.append(p)
        return files
    targets: list[Path] = []
    entry = ROOT / "dashboard.py"
    if entry.exists():
        targets.append(entry)
    dash_dir = ROOT / "dashboard"
    if dash_dir.is_dir():
        for p in sorted(dash_dir.rglob("*.py")):
            if "__pycache__" in p.parts:
                continue
            targets.append(p)
    return targets


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Wave 4 strict dashboard DB/security lint gate")
    parser.add_argument("--no-baseline", action="store_true", help="Ignore frozen baseline file")
    parser.add_argument("--baseline", type=Path, default=DEFAULT_BASELINE, help="Baseline JSON path")
    parser.add_argument("--paths", nargs="+", help="Lint specific file(s) or directory(ies)")
    parser.add_argument("--dump-baseline-json", action="store_true", help="Print findings as baseline JSON")
    args = parser.parse_args(argv)

    targets = _discover_targets(args.paths)
    findings: list[Finding] = []
    for path in targets:
        try:
            findings.extend(scan_file(path))
        except SyntaxError as exc:
            print(f"{_rel_path(path)}:{exc.lineno or 1} [SYNTAX_ERROR] {exc.msg}")
            return 1

    if args.dump_baseline_json:
        seen_keys: set[tuple[str, int, str, str]] = set()
        unique_entries = []
        for f in sorted(findings, key=lambda x: (x.file, x.line, x.rule)):
            key = (f.file, f.line, f.rule, f.fingerprint)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            unique_entries.append({
                "file": f.file,
                "line": f.line,
                "rule": f.rule,
                "fingerprint": f.fingerprint,
            })
        print(json.dumps({"version": 1, "entries": unique_entries}, indent=2))
        return 0

    baseline_set: set[tuple[str, int, str, str]] = set()
    if not args.no_baseline and not args.paths:
        baseline_set, baseline_errors = _load_baseline(args.baseline)
        if baseline_errors:
            print("Wave 4 dashboard lint gate baseline FAILED:")
            for err in baseline_errors:
                print("  " + err)
            return 1

    unbaselined = [
        f for f in findings
        if (f.file, f.line, f.rule, f.fingerprint) not in baseline_set
    ]

    if unbaselined:
        print("Wave 4 dashboard lint gate FAILED:")
        for f in sorted(unbaselined, key=lambda x: (x.file, x.line, x.rule)):
            print("  " + f.format())
        return 1

    print(
        f"Wave 4 dashboard lint gate OK "
        f"(scanned={len(targets)}, baselined={len(findings) - len(unbaselined)})"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
