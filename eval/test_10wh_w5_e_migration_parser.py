"""Parity, edge-case, and stat-cache tests for AM W5-E fast SQL migration lexer.

Verifies that ``infra.migration_runner._parse_sql_text`` and
``infra.migration_runner._parse_sql_file`` match the verbatim legacy
character-by-character parser byte-for-byte across all repository migrations
and tricky synthetic SQLite inputs, while enforcing safe bounded caching.
"""

from __future__ import annotations

import builtins
import concurrent.futures
import os
import time
from pathlib import Path

import pytest

import infra.migration_runner as mr


def _legacy_parse_sql_text(content: str) -> list[str]:
    """Verbatim pre-W5-E char-by-char parser kept as independent parity oracle."""
    statements: list[str] = []
    buf: list[str] = []
    block_stack: list[str] = []
    stmt_keywords: list[str] = []
    pending_space = False
    i = 0
    n = len(content)
    in_single = False
    in_double = False
    in_backtick = False
    in_bracket = False

    def _flush_space() -> None:
        nonlocal pending_space
        if pending_space and buf:
            buf.append(" ")
        pending_space = False

    def _is_create_trigger() -> bool:
        if len(stmt_keywords) < 2 or stmt_keywords[0] != "CREATE":
            return False
        if stmt_keywords[1] == "TRIGGER":
            return True
        return (
            len(stmt_keywords) >= 3
            and stmt_keywords[1] in ("TEMP", "TEMPORARY")
            and stmt_keywords[2] == "TRIGGER"
        )

    while i < n:
        ch = content[i]

        if in_single:
            buf.append(ch)
            if ch == "'":
                if i + 1 < n and content[i + 1] == "'":
                    buf.append("'")
                    i += 2
                    continue
                in_single = False
            i += 1
            continue

        if in_double:
            buf.append(ch)
            if ch == '"':
                if i + 1 < n and content[i + 1] == '"':
                    buf.append('"')
                    i += 2
                    continue
                in_double = False
            i += 1
            continue

        if in_backtick:
            buf.append(ch)
            if ch == "`":
                if i + 1 < n and content[i + 1] == "`":
                    buf.append("`")
                    i += 2
                    continue
                in_backtick = False
            i += 1
            continue

        if in_bracket:
            buf.append(ch)
            if ch == "]":
                in_bracket = False
            i += 1
            continue

        if ch == "-" and i + 1 < n and content[i + 1] == "-":
            nl = content.find("\n", i + 2)
            if nl == -1:
                break
            if buf:
                pending_space = True
            i = nl + 1
            continue

        if ch == "/" and i + 1 < n and content[i + 1] == "*":
            end_comment = content.find("*/", i + 2)
            if end_comment == -1:
                break
            if buf:
                pending_space = True
            i = end_comment + 2
            continue

        if ch in (" ", "\t", "\r", "\n"):
            if buf:
                pending_space = True
            i += 1
            continue

        if ch == "'":
            _flush_space()
            in_single = True
            buf.append(ch)
            i += 1
            continue

        if ch == '"':
            _flush_space()
            in_double = True
            buf.append(ch)
            i += 1
            continue

        if ch == "`":
            _flush_space()
            in_backtick = True
            buf.append(ch)
            i += 1
            continue

        if ch == "[":
            _flush_space()
            in_bracket = True
            buf.append(ch)
            i += 1
            continue

        if ch.isalpha() or ch == "_":
            _flush_space()
            j = i
            while j < n and (content[j].isalnum() or content[j] == "_"):
                j += 1
            word = content[i:j].upper()
            if len(stmt_keywords) < 3:
                stmt_keywords.append(word)
            if word == "BEGIN" and _is_create_trigger():
                block_stack.append("BEGIN")
            elif word == "CASE":
                block_stack.append("CASE")
            elif word == "END" and block_stack:
                block_stack.pop()
            buf.append(content[i:j])
            i = j
            continue

        if ch == ";" and not block_stack:
            stmt = "".join(buf).strip()
            if stmt:
                statements.append(stmt)
            buf = []
            stmt_keywords = []
            pending_space = False
            i += 1
            continue

        _flush_space()
        buf.append(ch)
        i += 1

    tail = "".join(buf).strip()
    if tail:
        statements.append(tail)
    return statements


SYNTHETIC_CASES: list[tuple[str, str]] = [
    ("empty", ""),
    ("ws_only", "   \t\r\n  "),
    ("comments_only", "-- line\n/* block\n   comment */\n-- tail"),
    ("semicolons_only", " ; ; -- c\n ; "),
    ("single_no_semi", "  SELECT  1\t+\r\n2  -- trailing comment"),
    ("begin_standalone", "BEGIN; INSERT INTO t VALUES (1); COMMIT;"),
    ("begin_transaction", "BEGIN TRANSACTION; DELETE FROM t; END;"),
    (
        "create_trigger_nested_case",
        "CREATE TRIGGER tr1 AFTER INSERT ON t BEGIN\n"
        "  UPDATE t SET v = CASE\n"
        "    WHEN NEW.a = 1 THEN CASE WHEN NEW.b = 'x;y' THEN '1;2' ELSE '3' END\n"
        "    ELSE 'it''s--ok /* keep */'\n"
        "  END WHERE id = NEW.id;\n"
        "  INSERT INTO log VALUES ('done');\n"
        "END;\n"
        "SELECT 1;",
    ),
    (
        "create_temp_trigger",
        "CREATE /*c1*/ TEMP --c2\n TRIGGER tr_temp BEFORE UPDATE ON t BEGIN\n"
        "  SELECT 1/*inside*/;\n"
        "END;\n"
        "CREATE TEMPORARY TRIGGER tr_tmp2 AFTER DELETE ON t BEGIN SELECT 2; END;",
    ),
    (
        "escaped_quotes_and_identifiers",
        "INSERT INTO \"a\"\"b\" (`c``d`, [e]f], [g--h /*k*/]) "
        "VALUES ('it''s', '''', 'a''b', '', \"--x\", `/*y*/`);",
    ),
    ("unclosed_single_quote", "SELECT 'unclosed string with '' escape; -- not comment"),
    ("unclosed_single_trailing_pair", "SELECT 'a''"),
    ("unclosed_double_quote", 'SELECT "unclosed ident;'),
    ("unclosed_backtick_quote", "SELECT `unclosed bt;"),
    ("unclosed_bracket_quote", "SELECT [unclosed br;"),
    ("unclosed_block_comment", "SELECT 1 /* unclosed comment\nSELECT 2;"),
    ("slash_star_slash", "SELECT 1 /*/ SELECT 2;"),
    ("empty_block_comment", "SELECT/**/1;"),
    ("adjacent_comments_and_ws", "SELECT/*c1*/  --c2\n\t/*c3*/1/*c4*/;"),
    ("standalone_dash_slash", "SELECT 1-2, 1---c\n3, a/b, a//*c*/d;"),
    ("cr_only_line_comment", "SELECT 1; -- comment\rSELECT 2;"),
    ("crlf_everywhere", "CREATE TABLE t (\r\n  id INT\r\n);\r\n-- c\r\nINSERT INTO t VALUES ('a\r\nb');\r\n"),
    ("digits_before_keywords", "123BEGIN; 456CREATE TRIGGER t BEGIN SELECT 1; END;"),
    ("unclosed_trigger_at_eof", "CREATE TRIGGER t AFTER INSERT ON a BEGIN SELECT 1; SELECT 2;"),
    ("unmatched_end", "END; SELECT 1; END;"),
    ("non_ascii_comments_strings", "-- em-dash — arrow →\nINSERT INTO t VALUES ('café—日本語');"),
    ("non_ascii_identifiers", "éBEGIN; BEGINé; BEGIN²; CREATE TABLE café (id INT);"),
    ("bare_quote_eof_single", "SELECT '"),
    ("bare_bracket_eof", "SELECT ["),
    ("case_outside_trigger", "CREATE TABLE t AS SELECT CASE WHEN 1 THEN 'a;b' ELSE 'c' END AS x;"),
    ("comment_before_semi", "SELECT 1/*c*/; SELECT 2 -- c\n;"),
    ("trailing_tail_after_unclosed_case", "SELECT CASE WHEN 1 THEN 2;"),
    ("trailing_non_ascii_gap", "SELECT café"),
]


class TestMigrationParserParity:
    """Byte-for-byte parity between fast lexer and legacy parser."""

    def test_import_resolves_in_current_checkout(self):
        repo_root = Path(__file__).resolve().parent.parent
        assert Path(mr.__file__).resolve().is_relative_to(repo_root)

    def test_parity_all_repo_migrations(self, tmp_path: Path):
        sql_files = sorted(mr.MIGRATIONS_DIR.glob("*.sql"))
        up_files = [p for p in sql_files if not p.name.endswith(".down.sql")]
        assert len(up_files) >= 89

        mr._PARSED_SQL_CACHE.clear()
        for path in sql_files:
            raw = path.read_text(encoding="utf-8")
            expected = _legacy_parse_sql_text(raw)
            actual_text = mr._parse_sql_text(raw)
            actual_file = mr._parse_sql_file(path)
            assert actual_text == expected, f"text mismatch in {path.name}"
            assert actual_file == expected, f"file mismatch in {path.name}"

        # Ensure second pass hits cache and returns identical fresh lists.
        for path in sql_files:
            expected = _legacy_parse_sql_text(path.read_text(encoding="utf-8"))
            cached_call = mr._parse_sql_file(path)
            assert cached_call == expected

    @pytest.mark.parametrize("name,sql", SYNTHETIC_CASES, ids=[c[0] for c in SYNTHETIC_CASES])
    def test_parity_synthetic_edge_cases(self, tmp_path: Path, name: str, sql: str):
        expected = _legacy_parse_sql_text(sql)
        assert mr._parse_sql_text(sql) == expected, f"text mismatch for {name}"

        sql_path = tmp_path / f"{name}.sql"
        sql_path.write_bytes(sql.encode("utf-8"))
        # Both legacy and new _parse_sql_file read with Python text-mode universal newlines.
        expected_file = _legacy_parse_sql_text(sql_path.read_text(encoding="utf-8"))
        assert mr._parse_sql_file(sql_path) == expected_file, f"file mismatch for {name}"

    def test_no_catastrophic_backtracking_on_large_ws_and_comments(self):
        sql = (
            "SELECT 1"
            + ("   \t\r\n  " * 3000)
            + ("-- comment line\n" * 1000)
            + ("/* block */ " * 1000)
            + "/* unclosed"
        )
        t0 = time.perf_counter()
        result = mr._parse_sql_text(sql)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        assert result == _legacy_parse_sql_text(sql)
        assert elapsed_ms < 250.0, f"lexer too slow: {elapsed_ms:.1f} ms"


class TestMigrationParserCache:
    """Stat-keyed caching, invalidation, immutability, eviction, and errors."""

    def setup_method(self):
        mr._PARSED_SQL_CACHE.clear()

    def test_cache_hit_avoids_reopen_and_protects_against_caller_mutation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        sql_path = tmp_path / "cached.sql"
        sql_path.write_text("CREATE TABLE a (id INT); SELECT 1;", encoding="utf-8")

        open_calls = 0
        real_open = builtins.open

        def counting_open(*args, **kwargs):
            nonlocal open_calls
            if args and str(args[0]) == str(sql_path):
                open_calls += 1
            return real_open(*args, **kwargs)

        monkeypatch.setattr(builtins, "open", counting_open)

        first = mr._parse_sql_file(sql_path)
        assert open_calls == 1
        assert first == ["CREATE TABLE a (id INT)", "SELECT 1"]

        # Mutate returned list; cached tuple must remain intact.
        first.append("MUTATED")
        first[0] = "CORRUPTED"

        second = mr._parse_sql_file(sql_path)
        assert open_calls == 1
        assert second == ["CREATE TABLE a (id INT)", "SELECT 1"]
        assert first is not second

        # Confirm cached entry is immutable tuple.
        for val in mr._PARSED_SQL_CACHE.values():
            assert isinstance(val, tuple)

    def test_cache_invalidates_on_size_change_mtime_change_and_atomic_rename(
        self, tmp_path: Path
    ):
        sql_path = tmp_path / "mod.sql"
        sql_path.write_text("SELECT 1;", encoding="utf-8")
        assert mr._parse_sql_file(sql_path) == ["SELECT 1"]

        # 1. Size change
        sql_path.write_text("SELECT 1; SELECT 2;", encoding="utf-8")
        assert mr._parse_sql_file(sql_path) == ["SELECT 1", "SELECT 2"]

        # 2. Same-size edit with explicit mtime_ns bump
        st_before = os.stat(sql_path)
        sql_path.write_text("SELECT 9; SELECT 8;", encoding="utf-8")
        os.utime(sql_path, ns=(st_before.st_atime_ns, st_before.st_mtime_ns + 1_000_000))
        assert mr._parse_sql_file(sql_path) == ["SELECT 9", "SELECT 8"]

        # 3. Atomic rename replacement (new inode, same size & forced identical mtime_ns)
        st_old = os.stat(sql_path)
        replacement = tmp_path / "mod.sql.tmp"
        replacement.write_text("SELECT 7; SELECT 6;", encoding="utf-8")
        os.utime(replacement, ns=(st_old.st_atime_ns, st_old.st_mtime_ns))
        os.replace(replacement, sql_path)
        assert mr._parse_sql_file(sql_path) == ["SELECT 7", "SELECT 6"]

    def test_cache_bounded_lru_eviction(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(mr, "_PARSED_SQL_CACHE_MAX", 3)
        paths = []
        for idx in range(5):
            p = tmp_path / f"m{idx}.sql"
            p.write_text(f"SELECT {idx};", encoding="utf-8")
            paths.append(p)

        mr._parse_sql_file(paths[0])
        mr._parse_sql_file(paths[1])
        mr._parse_sql_file(paths[2])
        assert len(mr._PARSED_SQL_CACHE) == 3

        # Touch paths[0] so paths[1] becomes LRU.
        mr._parse_sql_file(paths[0])
        mr._parse_sql_file(paths[3])
        assert len(mr._PARSED_SQL_CACHE) == 3

        cached_paths = {k[0] for k in mr._PARSED_SQL_CACHE.keys()}
        assert os.fspath(paths[1]) not in cached_paths
        assert {os.fspath(paths[0]), os.fspath(paths[2]), os.fspath(paths[3])} == cached_paths

        mr._parse_sql_file(paths[4])
        assert len(mr._PARSED_SQL_CACHE) == 3

    def test_missing_file_and_directory_propagate_oserror(self, tmp_path: Path):
        missing = tmp_path / "does_not_exist.sql"
        with pytest.raises(FileNotFoundError):
            mr._parse_sql_file(missing)
        assert len(mr._PARSED_SQL_CACHE) == 0

        with pytest.raises(IsADirectoryError):
            mr._parse_sql_file(tmp_path)
        assert len(mr._PARSED_SQL_CACHE) == 0

    def test_concurrent_reads_thread_safe(self):
        sql_files = sorted(mr.MIGRATIONS_DIR.glob("*.sql"))[:30]
        expected = {p: _legacy_parse_sql_text(p.read_text(encoding="utf-8")) for p in sql_files}
        mr._PARSED_SQL_CACHE.clear()

        def worker(_):
            for p in sql_files:
                assert mr._parse_sql_file(p) == expected[p]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(worker, range(16)))
