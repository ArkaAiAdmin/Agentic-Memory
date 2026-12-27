#!/usr/bin/env python3
"""Parity, fuzz, and syscall-count tests for W5-C:
tier_migration single-pass os.scandir + zero-regex parse_frontmatter fast path.
"""
from __future__ import annotations

import builtins
import datetime
import gzip
import io
import json
import math
import os
import random
import re
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import infra.frontmatter as fm  # noqa: E402
import tier_migration as tm  # noqa: E402


# ---------------------------------------------------------------------------
# Reference legacy implementations (verbatim semantics prior to W5-C)
# ---------------------------------------------------------------------------


def _ref_coerce(val):
    if val == "":
        return ""
    if val.startswith("[") and val.endswith("]"):
        try:
            return [str(it) for it in json.loads(val)]
        except (json.JSONDecodeError, ValueError):
            inner = val[1:-1]
            return [
                it.strip().strip('"').strip("'")
                for it in inner.split(",")
                if it.strip()
            ]
    if val.startswith("{") and val.endswith("}"):
        try:
            return json.loads(val)
        except (json.JSONDecodeError, ValueError):
            inner = val[1:-1]
            result = {}
            for pair in inner.split(","):
                pair = pair.strip()
                if ":" in pair:
                    k, _, v = pair.partition(":")
                    result[k.strip().strip('"').strip("'")] = (
                        v.strip().strip('"').strip("'")
                    )
            return result
    low = val.lower()
    if low in ("true", "1", "yes", "on"):
        return True
    if low in ("false", "0", "no", "off"):
        return False
    try:
        return int(val)
    except ValueError:
        pass
    try:
        return float(val)
    except ValueError:
        pass
    return val.strip('"').strip("'")


def _ref_parse_frontmatter(content):
    content_stripped = content.lstrip("\ufeff").lstrip()
    m = re.match(
        r"\A---\s*\r?\n(.*?)\r?\n---\s*(?:\r?\n|\Z)(.*)",
        content_stripped,
        re.DOTALL,
    )
    if not m:
        return ({}, content)
    yaml_text = m.group(1)
    body = m.group(2)
    metadata = {}
    pending_key = None
    pending_val_parts = []
    pending_list = None
    pending_dict = None
    for line in yaml_text.splitlines():
        raw = line
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if (
            pending_list is not None
            and raw.startswith(" ")
            and ":" in stripped.split("#", 1)[0]
            and not stripped.startswith("- ")
        ):
            k, _, v = stripped.partition(":")
            k = k.strip()
            v = _ref_coerce(v.strip().strip('"').strip("'"))
            if pending_list and isinstance(pending_list[-1], dict):
                pending_list[-1][k] = v
            continue
        if (
            pending_key is not None
            and (raw.startswith("  ") or raw.startswith("\t") or raw.startswith("- "))
            and stripped.startswith("- ")
        ):
            item_text = stripped[2:].strip()
            if item_text:
                if pending_list is None:
                    pending_list = []
                if ":" in item_text:
                    item_dict = {}
                    k, _, v = item_text.partition(":")
                    item_dict[k.strip()] = _ref_coerce(
                        v.strip().strip('"').strip("'")
                    )
                    pending_list.append(item_dict)
                else:
                    pending_list.append(_ref_coerce(item_text))
            continue
        if (
            pending_key is not None
            and raw.startswith(" ")
            and ":" in stripped.split("#", 1)[0]
        ):
            k, _, v = stripped.partition(":")
            k = k.strip()
            v = v.strip().strip('"').strip("'")
            if pending_dict is None:
                pending_dict = {}
            pending_dict[k] = v
            continue
        if (
            pending_key is not None
            and (raw.startswith(" ") or raw.startswith("\t"))
            and (":" not in stripped.split("#", 1)[0])
        ):
            pending_val_parts.append(stripped)
            continue
        if pending_key is not None:
            if pending_list is not None:
                metadata[pending_key] = pending_list
            elif pending_dict is not None:
                metadata[pending_key] = pending_dict
            else:
                metadata[pending_key] = _ref_coerce(" ".join(pending_val_parts).strip())
            pending_list = None
            pending_dict = None
            pending_val_parts = []
        if ":" not in stripped:
            continue
        key, _, val = stripped.partition(":")
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        pending_key = key
        pending_val_parts = [val] if val else []
    if pending_key is not None:
        if pending_list is not None:
            metadata[pending_key] = pending_list
        elif pending_dict is not None:
            metadata[pending_key] = pending_dict
        else:
            metadata[pending_key] = _ref_coerce(" ".join(pending_val_parts).strip())
    return (metadata, body)


def _values_equal(a, b) -> bool:
    if isinstance(a, float) and isinstance(b, float) and math.isnan(a) and math.isnan(b):
        return True
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        return a.keys() == b.keys() and all(_values_equal(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(_values_equal(x, y) for x, y in zip(a, b))
    return a == b


class TestFrontmatterParity(unittest.TestCase):
    def test_coerce_edge_cases(self):
        cases = [
            "",
            "true",
            "TRUE",
            "True",
            "yes",
            "YES",
            "on",
            "ON",
            "1",
            "false",
            "FALSE",
            "no",
            "NO",
            "off",
            "OFF",
            "0",
            "2",
            "42",
            "-7",
            "+99",
            "1_000",
            "3.14",
            "-0.5",
            ".25",
            "5.",
            "1e-5",
            "-2.5E+3",
            "nan",
            "NaN",
            "NAN",
            "+nan",
            "-nan",
            "inf",
            "INF",
            "-inf",
            "+inf",
            "infinity",
            "Infinity",
            "INFINITY",
            " 42 ",
            " -3.5 ",
            "\x1c42",
            "\u0661\u0662",  # Arabic-Indic digits
            "2026-12-27",
            "2026-12-27T10:30:00",
            "2026-12-27T10:30:00Z",
            "0x10",
            "9" * 5000,
            "nan ",
            "NaN\t",
            "inf ",
            "INF\n",
            "infinity ",
            "INFINITY  ",
            "plain text",
            "hello-world",
            '"quoted"',
            "'single'",
            '["a", "b", "c"]',
            "[a, b, c]",
            "[1, 2, 3]",
            "[]",
            '{"k": "v", "n": 2}',
            "{a: 1, b: two}",
            "{}",
        ]
        for val in cases:
            got = fm._coerce(val)
            exp = _ref_coerce(val)
            self.assertTrue(
                _values_equal(got, exp),
                f"_coerce({val!r}): got {got!r} ({type(got)}), expected {exp!r} ({type(exp)})",
            )

    def test_parse_frontmatter_edge_corpus(self):
        large_desc = "word " * 1200  # >4KB frontmatter
        corpus = [
            "",
            "no frontmatter at all",
            "---",
            "---\n",
            "---\n---\nbody",
            "---\n\n---\nbody",
            "---\ntitle: hi\n---\nbody",
            "---\ntitle: hi\n---\n\nActual body here",
            "---\ntitle: hi\n---\n\n  indented body",
            "---\ntitle: hi\n---\nline1\n\nline3\n",
            "---\ntitle: hi\n---",
            "---\ntitle: hi\n---   ",
            "---\ntitle: hi\n---\r",
            "---\ntitle: hi\n---\rbody",
            "---\ntitle: hi\n---  \nbody",
            "---\ntitle: hi\n---notcloser\nkey: val\n---\nbody",
            "---\ntitle: hi\n  ---indented-dashes\nkey: val\n---\nbody",
            "---\ntitle: hi\r\n---\r\nbody",
            "---\r\ntitle: hi\r\n---\r\n\r\nbody",
            "---\r\ntitle: hi\r\r\n---\nbody",
            "---\n\r\ntitle: hi\n---\nbody",
            "---\n\n   title: hi\n---\nbody",
            "\ufeff---\ntitle: bom\n---\nbody",
            "   \n\t---\ntitle: ws\n---\nbody",
            "\u00a0---\ntitle: nbsp\n---\nbody",
            "---\n   title: indented\n---\nbody",
            "---\n# comment\ntitle: hello # inline\n# another\ncreated: 2026-12-27\n---\nbody",
            "---\ntags: [a, b, c]\npinned: true\nimportance: 5\n---\nbody",
            '---\ntags: ["alpha", "beta"]\nscore: 1e-4\nratio: NaN\nlimit: Infinity\n---\nbody',
            "---\ndescription:\n  first line\n  second line\n  ---still inside\n---\nbody",
            "---\nitems:\n  - one\n  - two\n  - name: foo\n    count: 3\n---\nbody",
            "---\nmeta:\n  env: prod\n  region: us\n---\nbody",
            f"---\ncreated: 2026-01-01\ndescription: {large_desc.strip()}\ntags: [big]\n---\n\n# Big\n\nBody text\n",
            "---\ntitle: unclosed\ncreated: 2026-01-01\n",
            "---\ntitle: a\n---\ntext\n---\nmore\n",
            "---\nkey:\n---\nbody",
            "---\n---\nfoo: bar\n---\nbody",
            "---\ntitle: trailing-ws  \f\nkey : spaced \n---\nbody",
            "---\n\t- bare-dash\ntitle: ok\n---\nbody",
            "---\ntitle: inline-dict\ncfg: {a: 1, b: two}\n---\nbody",
            "---\ntitle: empty\nnot_a_kv_line\nnext: 2\n---\nbody",
            "---\n  only_indented: x\n---\nbody",
            "---\ntitle: hi\n---\x1c\nbody\n---\nmore",
            "---\n\x1c\n---\nfoo: bar\n---\nbody",
            "---\n\x1d\n---\nfoo: bar\n---\nbody",
            "---\n\x1e\n---\nfoo: bar\n---\nbody",
            "---\n\x1f\n---\nfoo: bar\n---\nbody",
            "\x1c---\ntitle: fs-sep\n---\nbody",
            "---\x1c\ntitle: fs-open\n---\nbody",
            "---\r \ntitle: cr-space\n---\nbody",
            "---\r\xc2\xa0\ntitle: cr-nbsp\n---\nbody",
            f"---\nbigint: {'9' * 5000}\nitems:\n  - score: \"inf \"\n    note: ok\n  - score: \"nan \"\n---\nbody",
        ]
        for idx, doc in enumerate(corpus):
            got = fm.parse_frontmatter(doc)
            exp = _ref_parse_frontmatter(doc)
            self.assertTrue(
                _values_equal(got[0], exp[0]) and got[1] == exp[1],
                f"Mismatch on corpus[{idx}] {doc[:60]!r}:\n  got={got!r}\n  exp={exp!r}",
            )

    def test_parse_frontmatter_fuzz_parity(self):
        rng = random.Random(20261227)
        vals = [
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
            "0",
            "1",
            "42",
            "-3",
            "3.14",
            "1e-5",
            "NaN",
            "inf",
            "Infinity",
            "2026-12-27",
            "2026-12-27T08:00:00",
            '"quoted"',
            "'single'",
            "plain",
            "[a, b]",
            '["x", "y"]',
            "{a: 1, b: 2}",
            "",
            "has # hash: inside",
        ]
        keys = ["created", "updated", "tags", "pinned", "importance", "title", "meta", "desc"]
        for trial in range(1000):
            prefix = rng.choice(["", "\ufeff", "  \n", "\n\t", "\u00a0"])
            eol = rng.choice(["\n", "\r\n"])
            open_trail = rng.choice(["", "  "])
            close_trail = rng.choice(["", "  ", "\n", "\r\n", "  \n  "])
            lines = []
            for _ in range(rng.randint(1, 8)):
                kind = rng.choice(["kv", "comment", "blank", "cont", "list", "dict", "dashes"])
                if kind == "kv":
                    lines.append(f"{rng.choice(keys)}: {rng.choice(vals)}")
                elif kind == "comment":
                    lines.append("  # comment" if rng.random() < 0.5 else "# comment")
                elif kind == "blank":
                    lines.append("")
                elif kind == "cont":
                    lines.append(f"  {rng.choice(['cont line', '---not-closer', 'more words'])}")
                elif kind == "list":
                    lines.append(f"  - {rng.choice(['item', 'k: v', '42', 'true'])}")
                elif kind == "dict":
                    lines.append(f"  sub: {rng.choice(vals)}")
                else:
                    lines.append(rng.choice(["---fake", "  ---"]))
            body = rng.choice(
                ["", "body", "  indented", "line1\n---\nline2\n", "\n\nbody\n"]
            )
            doc = f"{prefix}---{open_trail}{eol}{eol.join(lines)}{eol}---{close_trail}{body}"
            got = fm.parse_frontmatter(doc)
            exp = _ref_parse_frontmatter(doc)
            self.assertTrue(
                _values_equal(got[0], exp[0]) and got[1] == exp[1],
                f"Fuzz mismatch trial={trial} doc={doc!r}:\n  got={got!r}\n  exp={exp!r}",
            )


class TestTierMigrationSinglePassAndPrune(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp(prefix="w5c_tm_"))
        self.memdir = self.tmpdir / "memory"
        self.memdir.mkdir()

    def tearDown(self):
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _write_note(self, rel: str, *, age_days: int, pinned: bool = False, extra_fm: str = "", body: str = "Body"):
        path = self.memdir / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        created = (datetime.date.today() - datetime.timedelta(days=age_days)).isoformat()
        text = (
            f"---\ncreated: {created}\npinned: {'true' if pinned else 'false'}\n"
            f"tags: [w5c]\n{extra_fm}---\n\n{body}\n"
        )
        path.write_text(text, encoding="utf-8")
        return path

    def test_single_open_per_eligible_md_and_prunes_archive_global(self):
        # Eligible notes: 5 files
        self._write_note("lessons/cold.md", age_days=120)
        self._write_note("lessons/warm.md", age_days=20)
        self._write_note("lessons/pinned.md", age_days=200, pinned=True)
        self._write_note("decisions/archived.md", age_days=200, extra_fm="archived: true\n")
        bin_path = self.memdir / "lessons" / "binary.md"
        bin_path.write_bytes(b"\x00\x01binary")
        # Non-eligible files/dirs
        (self.memdir / "MEMORY.md").write_text("# root\n", encoding="utf-8")
        (self.memdir / "lessons" / "notes.txt").write_text("ignored", encoding="utf-8")
        self._write_note("archive/old.md", age_days=300)
        self._write_note("archive/nested/deeper.md", age_days=300)
        self._write_note("global/shared.md", age_days=300)
        self._write_note("global/nested/deeper.md", age_days=300)

        scandir_calls: list[str] = []
        real_scandir = os.scandir

        def spy_scandir(path="."):
            scandir_calls.append(str(path))
            return real_scandir(path)

        opened_reads: list[str] = []
        real_open = builtins.open
        real_io_open = io.open

        def spy_open(file, mode="r", *args, **kwargs):
            actual_mode = kwargs.get("mode", mode)
            if ("r" in str(actual_mode) or actual_mode is None) and str(file).endswith(".md"):
                opened_reads.append(str(file))
            return real_open(file, mode, *args, **kwargs)

        def spy_io_open(file, mode="r", *args, **kwargs):
            actual_mode = kwargs.get("mode", mode)
            if ("r" in str(actual_mode) or actual_mode is None) and str(file).endswith(".md"):
                opened_reads.append(str(file))
            return real_io_open(file, mode, *args, **kwargs)

        with (
            mock.patch.object(os, "scandir", side_effect=spy_scandir),
            mock.patch.object(builtins, "open", side_effect=spy_open),
            mock.patch.object(io, "open", side_effect=spy_io_open),
        ):
            stats_dry = tm.archive_cold_files(self.memdir, dry_run=True)

        # Must NEVER descend into archive/ or global/
        for p in scandir_calls:
            rel = Path(p).resolve().relative_to(self.memdir.resolve()) if p != str(self.memdir) else Path(".")
            self.assertNotIn(rel.parts[0] if rel.parts else "", ("archive", "global"), f"Descended into {p}")

        # Exactly 1 read open per eligible .md file (5 total), zero for MEMORY.md / archive / global / .txt
        self.assertEqual(len(opened_reads), 5, f"Expected 5 opens, got {len(opened_reads)}: {opened_reads}")
        self.assertEqual(len(set(opened_reads)), 5)
        self.assertTrue(all("MEMORY.md" not in p for p in opened_reads))
        self.assertTrue(all("/archive/" not in p and "/global/" not in p for p in opened_reads))

        self.assertEqual(stats_dry["archived"], 1)
        self.assertEqual(stats_dry["pinned_protected"], 1)
        self.assertEqual(stats_dry["skip_reasons"]["not_cold"], 1)
        self.assertEqual(stats_dry["skip_reasons"]["binary"], 1)
        self.assertEqual(stats_dry["skip_reasons"]["already_archived"], 1)
        self.assertEqual(stats_dry["skip_reasons"]["archive_or_global"], 2)
        self.assertEqual(stats_dry["skipped"], 5)

        # dry_run=False must also open each eligible file for read strictly once
        opened_reads.clear()
        with (
            mock.patch.object(builtins, "open", side_effect=spy_open),
            mock.patch.object(io, "open", side_effect=spy_io_open),
        ):
            stats_live = tm.archive_cold_files(self.memdir, dry_run=False)

        self.assertEqual(len(opened_reads), 5, f"Live run expected 5 read opens, got {len(opened_reads)}: {opened_reads}")
        self.assertEqual(stats_live, stats_dry)

    def test_large_frontmatter_and_chunk_boundary_parity(self):
        # >4KB frontmatter for cold, warm, pinned
        big_desc = "alpha " * 900  # ~5.4KB YAML
        self._write_note(
            "lessons/big_cold.md",
            age_days=150,
            extra_fm=f"desc: {big_desc}\n",
            body="UNIQUE_BIG_COLD_BODY_MARKER " * 50,
        )
        self._write_note(
            "lessons/big_warm.md",
            age_days=10,
            extra_fm=f"desc: {big_desc}\n",
            body="BIG_WARM_BODY",
        )
        self._write_note(
            "lessons/big_pinned.md",
            age_days=300,
            pinned=True,
            extra_fm=f"desc: {big_desc}\n",
            body="BIG_PINNED_BODY",
        )
        # Closer straddling exact 4096-byte boundary with \r\n
        base_prefix = "---\ncreated: 2024-01-01\npad: "
        pad_len = 4096 - len(base_prefix) - 2  # puts \n--- right at boundary
        boundary_path = self.memdir / "lessons" / "boundary_crlf.md"
        boundary_path.write_bytes(
            (base_prefix + ("x" * pad_len) + "\n---\r\n\r\nBOUNDARY_BODY_OK\n").encode("utf-8")
        )
        # NBSP before opening ---
        nbsp_path = self.memdir / "lessons" / "nbsp.md"
        nbsp_path.write_text("\u00a0---\ncreated: 2024-01-01\npinned: true\n---\n\nbody\n", encoding="utf-8")

        dry = tm.archive_cold_files(self.memdir, dry_run=True)
        self.assertEqual(dry["archived"], 2)  # big_cold + boundary_crlf
        self.assertEqual(dry["pinned_protected"], 2)  # big_pinned + nbsp
        self.assertEqual(dry["skip_reasons"]["not_cold"], 1)

        live = tm.archive_cold_files(self.memdir, dry_run=False)
        self.assertEqual(live, dry)

        bundles = list((self.memdir / "archive").glob("lessons_*.md.gz"))
        self.assertEqual(len(bundles), 1)
        with gzip.open(bundles[0], "rt", encoding="utf-8") as gz:
            bundle_text = gz.read()
        self.assertIn("UNIQUE_BIG_COLD_BODY_MARKER", bundle_text)
        self.assertIn("BOUNDARY_BODY_OK", bundle_text)

    def test_null_byte_after_1024_not_treated_as_binary(self):
        p = self.memdir / "lessons" / "late_null.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        content = b"---\ncreated: 2024-01-01\n---\n\n" + (b"a" * 1200) + b"\x00tail"
        p.write_bytes(content)
        stats = tm.archive_cold_files(self.memdir, dry_run=True)
        self.assertEqual(stats["skip_reasons"]["binary"], 0)
        self.assertEqual(stats["archived"], 1)

    def test_run_tier_migration_dry_run_no_archive_created(self):
        self._write_note("lessons/cold.md", age_days=120)
        result = tm.run_tier_migration(self.memdir, dry_run=True)
        self.assertEqual(result["cold"]["archived"], 1)
        self.assertFalse((self.memdir / "archive").exists())

    def test_symlinked_directory_not_followed(self):
        ext_dir = self.tmpdir / "external"
        ext_dir.mkdir()
        (ext_dir / "ext.md").write_text("---\ncreated: 2024-01-01\n---\n\next\n", encoding="utf-8")
        link_dir = self.memdir / "linked"
        os.symlink(ext_dir, link_dir)
        stats = tm.archive_cold_files(self.memdir, dry_run=True)
        self.assertEqual(stats["archived"], 0)

    def test_r1_regression_oversized_int_does_not_crash_migration(self):
        p = self.memdir / "lessons" / "huge_int.md"
        p.parent.mkdir(parents=True, exist_ok=True)
        huge = "9" * 5000
        p.write_text(
            f"---\ncreated: 2020-01-01\nvalue: {huge}\n---\n\nhuge int note\n",
            encoding="utf-8",
        )
        got_meta, _ = fm.parse_frontmatter(p.read_text(encoding="utf-8"))
        self.assertTrue(math.isinf(got_meta["value"]))
        stats = tm.archive_cold_files(self.memdir, dry_run=True)
        self.assertEqual(stats["archived"], 1)

    def test_r1_regression_blank_line_and_opener_edge_cases_protect_pinned(self):
        cases = {
            "blank_then_dashes.md": b"---\n\n---\ncreated: 2020-01-01\npinned: true\n---\nbody\n",
            "nbsp_after_opener.md": b"---\xc2\xa0\ncreated: 2020-01-01\npinned: true\n---\nbody\n",
            "cr_space_after_opener.md": b"---\r \ncreated: 2020-01-01\npinned: true\n---\nbody\n",
            "cr_cr_after_opener.md": b"---\r\r\ncreated: 2020-01-01\npinned: true\n---\nbody\n",
            "x1c_before_opener.md": b"\x1c---\ncreated: 2020-01-01\npinned: true\n---\nbody\n",
            "x1c_after_opener.md": b"---\x1c\ncreated: 2020-01-01\npinned: true\n---\nbody\n",
            "x1f_after_closer.md": b"---\ncreated: 2020-01-01\npinned: true\n---\x1f\nbody\n",
            "nbsp_after_closer.md": b"---\ncreated: 2020-01-01\npinned: true\n---\xc2\xa0\nbody\n",
        }
        for name, raw in cases.items():
            p = self.memdir / "lessons" / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(raw)
            old_ts = datetime.datetime(2020, 1, 1).timestamp()
            os.utime(p, (old_ts, old_ts))

        # Verify direct _find_frontmatter_end_bytes contract for Blocker #2
        self.assertIsNone(tm._find_frontmatter_end_bytes(cases["blank_then_dashes.md"]))
        self.assertIsNone(tm._find_frontmatter_end_bytes(cases["nbsp_after_opener.md"]))
        self.assertIsNone(tm._find_frontmatter_end_bytes(cases["cr_space_after_opener.md"]))
        self.assertIsNone(tm._find_frontmatter_end_bytes(cases["cr_cr_after_opener.md"]))
        self.assertIsNone(tm._find_frontmatter_end_bytes(cases["nbsp_after_closer.md"]))
        self.assertGreater(tm._find_frontmatter_end_bytes(cases["x1c_before_opener.md"]), 0)
        self.assertGreater(tm._find_frontmatter_end_bytes(cases["x1c_after_opener.md"]), 0)
        self.assertGreater(tm._find_frontmatter_end_bytes(cases["x1f_after_closer.md"]), 0)

        dry = tm.archive_cold_files(self.memdir, dry_run=True)
        self.assertEqual(dry["pinned_protected"], len(cases))
        self.assertEqual(dry["archived"], 0)

        live = tm.archive_cold_files(self.memdir, dry_run=False)
        self.assertEqual(live, dry)
        for name, raw in cases.items():
            self.assertEqual((self.memdir / "lessons" / name).read_bytes(), raw)

    def test_r1_regression_non_ascii_leading_and_unclosed_fm_linear(self):
        # 1) Multi-KB emoji/CJK notes must bail out on chunk 1 without reading the whole file
        emoji_p = self.memdir / "lessons" / "emoji_big.md"
        cjk_p = self.memdir / "lessons" / "cjk_big.md"
        emoji_p.parent.mkdir(parents=True, exist_ok=True)
        emoji_p.write_text("📝 " + ("a" * 32768), encoding="utf-8")
        cjk_p.write_text("日本語タイトル\n" + ("b" * 32768), encoding="utf-8")
        nbsp_big_p = self.memdir / "lessons" / "nbsp_big.md"
        nbsp_big_p.write_text(
            "\u00a0---\ncreated: 2020-01-01\npinned: true\n---\n" + ("c" * 32768),
            encoding="utf-8",
        )
        old_ts = datetime.datetime(2020, 1, 1).timestamp()
        os.utime(nbsp_big_p, (old_ts, old_ts))

        self.assertEqual(tm._find_frontmatter_end_bytes(emoji_p.read_bytes()), 0)
        self.assertEqual(tm._find_frontmatter_end_bytes(cjk_p.read_bytes()), 0)
        self.assertEqual(tm._scan_frontmatter_end_bytes(nbsp_big_p.read_bytes(), 0), (None, -1))

        read_sizes: dict[str, list[int]] = {}
        real_open = builtins.open

        class _SpyFile:
            def __init__(self, f, path):
                self._f = f
                self._path = path

            def read(self, size=-1):
                data = self._f.read(size)
                read_sizes.setdefault(self._path, []).append(len(data))
                return data

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return self._f.__exit__(*exc)

        def spy_open(file, mode="r", *args, **kwargs):
            f = real_open(file, mode, *args, **kwargs)
            p_str = str(file)
            if p_str.endswith((".md",)) and "rb" in str(mode):
                return _SpyFile(f, p_str)
            return f

        with mock.patch.object(builtins, "open", side_effect=spy_open):
            stats = tm.archive_cold_files(self.memdir, dry_run=True)

        self.assertEqual(len(read_sizes[str(emoji_p)]), 1)
        self.assertEqual(read_sizes[str(emoji_p)][0], tm._FM_READ_CHUNK)
        self.assertEqual(len(read_sizes[str(cjk_p)]), 1)
        self.assertEqual(read_sizes[str(cjk_p)][0], tm._FM_READ_CHUNK)
        # NBSP-leading note reads chunk 1 + single f.read() remainder (2 calls total, not 9)
        self.assertEqual(len(read_sizes[str(nbsp_big_p)]), 2)
        self.assertEqual(stats["pinned_protected"], 1)

        # 2) Unclosed '---' multi-KB note must advance search_from monotonically (O(N))
        unclosed_dir = self.tmpdir / "single_unclosed"
        (unclosed_dir / "lessons").mkdir(parents=True)
        unclosed_p = unclosed_dir / "lessons" / "unclosed_big.md"
        unclosed_p.write_text("---\ntitle: unclosed\n" + ("x" * 65536), encoding="utf-8")
        seen_offsets: list[int] = []
        real_scan = tm._scan_frontmatter_end_bytes

        def spy_scan(buf, search_from=0):
            seen_offsets.append(search_from)
            return real_scan(buf, search_from)

        with mock.patch.object(tm, "_scan_frontmatter_end_bytes", side_effect=spy_scan):
            tm.archive_cold_files(unclosed_dir, dry_run=True)

        self.assertGreater(len(seen_offsets), 10)
        self.assertEqual(seen_offsets[0], 0)
        for prev, nxt in zip(seen_offsets, seen_offsets[1:]):
            self.assertGreater(nxt, prev, f"Non-advancing search_from: {seen_offsets[:10]}")

        # 3) Closing '---' followed by spaces spanning the 4096-byte chunk boundary
        space_pad = " " * 20
        prefix = "---\ncreated: 2020-01-01\npad: "
        fill = "z" * (4096 - len(prefix) - 6)  # puts '\n---' + spaces across byte 4096
        span_p = self.memdir / "lessons" / "closer_spaces_span.md"
        span_p.write_bytes(
            (prefix + fill + "\n---" + space_pad + "\nSPAN_BODY_OK\n").encode("utf-8")
        )
        # Verify archive_cold_files finds the closer and reads SPAN_BODY_OK cleanly
        single_dir = self.tmpdir / "single_span"
        (single_dir / "lessons").mkdir(parents=True)
        shutil.copy2(span_p, single_dir / "lessons" / "span.md")
        span_stats = tm.archive_cold_files(single_dir, dry_run=False)
        self.assertEqual(span_stats["archived"], 1)
        bundle = next((single_dir / "archive").glob("lessons_*.md.gz"))
        with gzip.open(bundle, "rt", encoding="utf-8") as gz:
            self.assertIn("SPAN_BODY_OK", gz.read())

    def test_r1_regression_float_words_trailing_ws_and_sep_chars(self):
        self.assertTrue(math.isnan(fm._coerce("nan ")))
        self.assertTrue(math.isinf(fm._coerce("inf ")))
        self.assertTrue(math.isinf(fm._coerce("infinity ")))
        meta, _ = fm.parse_frontmatter(
            '---\nscores:\n  - val: "inf "\n  - val: "nan "\n  - val: "infinity "\n---\nbody\n'
        )
        self.assertTrue(math.isinf(meta["scores"][0]["val"]))
        self.assertTrue(math.isnan(meta["scores"][1]["val"]))
        self.assertTrue(math.isinf(meta["scores"][2]["val"]))
        for sep in ("\x1c", "\x1d", "\x1e", "\x1f"):
            doc = f"---\ntitle: hi\n---{sep}\nbody\n---\nmore"
            self.assertEqual(fm.parse_frontmatter(doc), _ref_parse_frontmatter(doc))
            doc2 = f"---\n{sep}\n---\nfoo: bar\n---\nbody"
            self.assertEqual(fm.parse_frontmatter(doc2), _ref_parse_frontmatter(doc2))


if __name__ == "__main__":
    unittest.main(verbosity=2)
