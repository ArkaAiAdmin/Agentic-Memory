"""Tests for deterministic timestamp handling in gen_doc_meta.py & verify_doc_meta.py."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(REPO_ROOT / "scripts"))

import gen_doc_meta  # noqa: E402
import verify_doc_meta  # noqa: E402


def _sample_live_meta(**overrides: int) -> dict[str, int]:
    base = {
        "schema_version": 84,
        "num_migrations": 85,
        "num_mcp_modules": 32,
        "num_core_tools": 19,
        "num_admin_tools": 92,
        "num_deprecated_tools": 3,
        "num_total_tools": 111,
        "num_cron_scripts": 55,
        "num_hooks": 7,
        "num_tests": 6355,
        "num_test_files": 420,
        "num_test_functions": 6176,
        "num_tables_visible": 109,
        "loc_production": 157468,
        "loc_test": 175637,
        "loc_total": 333105,
    }
    base.update(overrides)
    return base


def _write_meta(
    path: Path,
    *,
    last_verified: str | None = "2026-01-15",
    last_meta_regenerated: str | None = "2026-01-15",
    provenance_overrides: dict | None = None,
    **metric_overrides: int,
) -> str:
    data: dict = _sample_live_meta(**metric_overrides)
    if last_verified is not None:
        data["last_verified"] = last_verified
    prov = dict(gen_doc_meta.PROVENANCE_BLOCK)
    if last_meta_regenerated is not None:
        prov["last_meta_regenerated"] = last_meta_regenerated
    if provenance_overrides:
        prov.update(provenance_overrides)
    data["provenance"] = prov
    raw = json.dumps(data, indent=2) + "\n"
    path.write_text(raw, encoding="utf-8")
    return raw


def _patch_gen(monkeypatch: pytest.MonkeyPatch, live: dict[str, int], utc_day: str) -> None:
    monkeypatch.setattr(gen_doc_meta, "get_meta_for_json", lambda: dict(live))
    monkeypatch.setattr(gen_doc_meta, "_collect_pytest_count", lambda: live.get("num_tests"))
    monkeypatch.setattr(gen_doc_meta, "_utc_today", lambda: utc_day)


def test_provenance_block_has_no_import_time_date() -> None:
    assert "last_meta_regenerated" not in gen_doc_meta.PROVENANCE_BLOCK


def test_utc_today_returns_utc_iso_date() -> None:
    expected = datetime.now(timezone.utc).date().isoformat()
    assert gen_doc_meta._utc_today() == expected
    assert verify_doc_meta._utc_today().isoformat() == expected


def test_unchanged_metrics_preserve_dates_and_bytes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    meta_path = tmp_path / "_meta.json"
    original_raw = _write_meta(
        meta_path,
        last_verified="2026-01-15",
        last_meta_regenerated="2026-01-15",
    )
    mtime_before = meta_path.stat().st_mtime_ns
    _patch_gen(monkeypatch, _sample_live_meta(), "2026-12-26")

    rc = gen_doc_meta.main(["--meta-path", str(meta_path)])
    assert rc == 0
    assert meta_path.read_text(encoding="utf-8") == original_raw
    assert meta_path.stat().st_mtime_ns == mtime_before

    parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    assert parsed["last_verified"] == "2026-01-15"
    assert parsed["provenance"]["last_meta_regenerated"] == "2026-01-15"

    out = capsys.readouterr().out
    assert "Unchanged" in out
    assert "preserved last_verified=2026-01-15" in out


def test_touch_dates_updates_timestamps_when_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    meta_path = tmp_path / "_meta.json"
    _write_meta(
        meta_path,
        last_verified="2026-01-15",
        last_meta_regenerated="2026-01-15",
    )
    _patch_gen(monkeypatch, _sample_live_meta(), "2026-12-26")

    rc = gen_doc_meta.main(["--meta-path", str(meta_path), "--touch-dates"])
    assert rc == 0
    parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    assert parsed["last_verified"] == "2026-12-26"
    assert parsed["provenance"]["last_meta_regenerated"] == "2026-12-26"
    assert "Updated" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("field", "new_value"),
    [
        ("num_tests", 6356),
        ("loc_total", 333110),
    ],
)
def test_changed_metric_updates_timestamps(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    field: str,
    new_value: int,
) -> None:
    meta_path = tmp_path / "_meta.json"
    _write_meta(
        meta_path,
        last_verified="2026-01-15",
        last_meta_regenerated="2026-01-15",
    )
    _patch_gen(monkeypatch, _sample_live_meta(**{field: new_value}), "2026-12-26")

    rc = gen_doc_meta.main(["--meta-path", str(meta_path)])
    assert rc == 0
    parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    assert parsed[field] == new_value
    assert parsed["last_verified"] == "2026-12-26"
    assert parsed["provenance"]["last_meta_regenerated"] == "2026-12-26"


def test_changed_non_timestamp_provenance_updates_timestamps(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta_path = tmp_path / "_meta.json"
    _write_meta(
        meta_path,
        last_verified="2026-01-15",
        last_meta_regenerated="2026-01-15",
        provenance_overrides={"num_total_tools_note": "outdated note"},
    )
    _patch_gen(monkeypatch, _sample_live_meta(), "2026-12-26")

    rc = gen_doc_meta.main(["--meta-path", str(meta_path)])
    assert rc == 0
    parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    assert parsed["provenance"]["num_total_tools_note"] == (
        "111 unique = len(set(CORE_TOOLS) | set(ADMIN_TOOLS) | set(DEPRECATED)) = "
        "19 CORE + 92 ADMIN (3 DEPRECATED are a subset of ADMIN)."
    )
    assert parsed["last_verified"] == "2026-12-26"
    assert parsed["provenance"]["last_meta_regenerated"] == "2026-12-26"


def test_fresh_creation_stamps_utc_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta_path = tmp_path / "nested" / "_meta.json"
    assert not meta_path.exists()
    _patch_gen(monkeypatch, _sample_live_meta(), "2026-12-26")

    rc = gen_doc_meta.main(["--meta-path", str(meta_path)])
    assert rc == 0
    assert meta_path.exists()

    parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    for field, val in _sample_live_meta().items():
        assert parsed[field] == val
    assert parsed["last_verified"] == "2026-12-26"
    assert parsed["provenance"]["last_meta_regenerated"] == "2026-12-26"
    assert parsed["provenance"]["num_total_tools_note"] == (
        "111 unique = len(set(CORE_TOOLS) | set(ADMIN_TOOLS) | set(DEPRECATED)) = "
        "19 CORE + 92 ADMIN (3 DEPRECATED are a subset of ADMIN)."
    )


@pytest.mark.parametrize(
    ("last_verified", "last_meta_regenerated"),
    [
        (None, "2026-01-15"),
        ("2026-01-15", None),
        (None, None),
        ("not-a-date", "2026-01-15"),
        ("2026-01-15", "2026/01/01"),
        ("2026-13-45", "2026-01-15"),
        ("   ", "2026-01-15"),
    ],
)
def test_missing_timestamps_get_stamped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    last_verified: str | None,
    last_meta_regenerated: str | None,
) -> None:
    meta_path = tmp_path / "_meta.json"
    _write_meta(
        meta_path,
        last_verified=last_verified,
        last_meta_regenerated=last_meta_regenerated,
    )
    _patch_gen(monkeypatch, _sample_live_meta(), "2026-12-26")

    rc = gen_doc_meta.main(["--meta-path", str(meta_path)])
    assert rc == 0
    parsed = json.loads(meta_path.read_text(encoding="utf-8"))
    assert parsed["last_verified"] == "2026-12-26"
    assert parsed["provenance"]["last_meta_regenerated"] == "2026-12-26"


def test_default_meta_path_respects_monkeypatch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    meta_path = tmp_path / "_meta.json"
    original_raw = _write_meta(
        meta_path,
        last_verified="2026-01-15",
        last_meta_regenerated="2026-01-15",
    )
    monkeypatch.setattr(gen_doc_meta, "META_PATH", meta_path)
    _patch_gen(monkeypatch, _sample_live_meta(), "2026-12-26")

    rc = gen_doc_meta.main([])
    assert rc == 0
    assert meta_path.read_text(encoding="utf-8") == original_raw


def test_verify_doc_meta_passes_with_older_dates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    meta_path = tmp_path / "_meta.json"
    _write_meta(
        meta_path,
        last_verified="2026-01-01",
        last_meta_regenerated="2026-01-01",
    )
    monkeypatch.setattr(verify_doc_meta, "META_PATH", meta_path)
    monkeypatch.setattr(verify_doc_meta, "_get_live_values", lambda: (_sample_live_meta(), {}))
    monkeypatch.setattr(verify_doc_meta, "_utc_today", lambda: date(2026, 12, 26))
    monkeypatch.setattr(sys, "argv", ["verify_doc_meta.py"])

    rc = verify_doc_meta.main()
    assert rc == 0
    out = capsys.readouterr().out
    assert "All 16 fields match live code" in out
    assert "WARN" in out
    assert "--touch-dates" in out


def test_verify_doc_meta_warns_on_malformed_dates_without_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    meta_path = tmp_path / "_meta.json"
    _write_meta(
        meta_path,
        last_verified="not-a-date",
        last_meta_regenerated="2026/01/01",
    )
    monkeypatch.setattr(verify_doc_meta, "META_PATH", meta_path)
    monkeypatch.setattr(verify_doc_meta, "_get_live_values", lambda: (_sample_live_meta(), {}))
    monkeypatch.setattr(sys, "argv", ["verify_doc_meta.py"])

    rc = verify_doc_meta.main()
    assert rc == 0
    out = capsys.readouterr().out
    assert "last_verified='not-a-date'" in out
    assert "last_meta_regenerated='2026/01/01'" in out


def test_verify_doc_meta_markdown_mode_with_older_date(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    meta_path = tmp_path / "_meta.json"
    _write_meta(
        meta_path,
        last_verified="2026-01-01",
        last_meta_regenerated="2026-01-01",
    )
    monkeypatch.setattr(verify_doc_meta, "META_PATH", meta_path)
    monkeypatch.setattr(verify_doc_meta, "_get_live_values", lambda: (_sample_live_meta(), {}))
    monkeypatch.setattr(sys, "argv", ["verify_doc_meta.py", "--markdown"])

    rc = verify_doc_meta.main()
    assert rc == 0
    out = capsys.readouterr().out
    assert "Last verified: 2026-01-01" in out
    assert "WARN" not in out
