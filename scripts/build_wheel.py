#!/usr/bin/env python3
"""Build clean namespaced wheel artifact for agentic-memory."""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
import tempfile
import tomllib
import zipfile
from pathlib import Path

CORE_SUBPACKAGES = (
    "infra",
    "infra_cloud",
    "save",
    "search",
    "cron",
    "hooks",
    "kg",
    "fact",
    "mcp_surface",
    "knowledge_graph",
    "recall",
    "background",
    "backfill",
    "belief",
    "coordination",
    "crdt",
    "dashboard",
    "reasoning",
)


def _verify_wheel(wheel_path: Path, version: str, present_subpackages: list[str]) -> None:
    dist_info_name = f"agentic_memory-{version}.dist-info"
    with zipfile.ZipFile(wheel_path, "r") as zf:
        names = set(zf.namelist())
        top_levels = {p.split("/", 1)[0] for p in names}
        print(f"    Top-level items in wheel: {sorted(top_levels)}")
        pollution = top_levels - {"agentic_memory", dist_info_name}
        if pollution:
            raise AssertionError(f"Wheel pollutes site-packages with: {sorted(pollution)}")

        missing_pkgs = [
            sub
            for sub in present_subpackages
            if not any(n.startswith(f"agentic_memory/{sub}/") for n in names)
        ]
        if missing_pkgs:
            raise AssertionError(f"Wheel is missing runtime subpackages: {missing_pkgs}")

        up_sql = sorted(
            n for n in names
            if n.startswith("agentic_memory/migrations/")
            and n.endswith(".sql")
            and not n.endswith(".down.sql")
        )
        down_sql = sorted(
            n for n in names
            if n.startswith("agentic_memory/migrations/")
            and n.endswith(".down.sql")
        )
        if "agentic_memory/migrations/000_base_schema.sql" not in names or not down_sql:
            raise AssertionError(
                f"Wheel is missing migrations/ SQL assets (up={len(up_sql)}, down={len(down_sql)})"
            )
        print(
            f"    Verified {len(present_subpackages)} runtime subpackages "
            f"and {len(up_sql)} up / {len(down_sql)} down migrations."
        )


def build_wheel(outdir: Path | None = None, check: bool = False) -> Path:
    root = Path(__file__).resolve().parent.parent
    tmp_outdir_ctx: tempfile.TemporaryDirectory[str] | None = None

    if outdir is not None:
        dist_dir = outdir.resolve()
        dist_dir.mkdir(parents=True, exist_ok=True)
    elif check:
        tmp_outdir_ctx = tempfile.TemporaryDirectory(prefix="agentic_mem_wheel_check_")
        dist_dir = Path(tmp_outdir_ctx.name)
    else:
        dist_dir = root / "dist"
        shutil.rmtree(dist_dir, ignore_errors=True)
        dist_dir.mkdir(exist_ok=True)

    python_bin = sys.executable
    venv_py = root / "venv" / "bin" / "python"
    if venv_py.exists():
        python_bin = str(venv_py)

    print(
        f"[Build] Building clean namespaced agentic-memory wheel from {root} "
        f"into {dist_dir} using {python_bin}..."
    )

    try:
        with open(root / "pyproject.toml", "rb") as f:
            pyproject_data = tomllib.load(f)
        project = pyproject_data["project"]
        version = project["version"]
        description = project["description"]
        install_requires = project.get("dependencies", [])
        extras_require = project.get("optional-dependencies", {})
        scripts = project.get("scripts", {})
        console_scripts = [
            f"{name} = {target}" if target.startswith("agentic_memory:") else f"{name} = agentic_memory.{target}"
            for name, target in scripts.items()
        ]

        present_subpackages: list[str] = []

        # Create temporary staging directory
        with tempfile.TemporaryDirectory(prefix="agentic_mem_build_") as tmpdir:
            staging = Path(tmpdir)
            pkg_dir = staging / "agentic_memory"
            pkg_dir.mkdir(parents=True)

            # 1. Copy agentic_memory/ subpackage
            src_pkg = root / "agentic_memory"
            if src_pkg.exists():
                for item in src_pkg.iterdir():
                    if item.name in ("__pycache__", ".pytest_cache"):
                        continue
                    if item.is_dir():
                        shutil.copytree(item, pkg_dir / item.name)
                    else:
                        shutil.copy2(item, pkg_dir / item.name)

            # 2. Copy all core runtime subpackages into agentic_memory/
            for sub in CORE_SUBPACKAGES:
                sub_src = root / sub
                if sub_src.exists() and sub_src.is_dir():
                    dest = pkg_dir / sub
                    if dest.exists():
                        shutil.rmtree(dest)
                    shutil.copytree(
                        sub_src,
                        dest,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
                    )
                    present_subpackages.append(sub)

            # 3. Copy SQL migrations into agentic_memory/migrations/
            migrations_src = root / "migrations"
            if migrations_src.is_dir():
                migrations_dst = pkg_dir / "migrations"
                migrations_dst.mkdir(parents=True, exist_ok=True)
                for sql_file in sorted(migrations_src.glob("*.sql")):
                    shutil.copy2(sql_file, migrations_dst / sql_file.name)

            # 4. Copy root .py modules into agentic_memory/
            excluded_files = {"setup.py", "sitecustomize.py", "conftest.py"}
            for f in root.glob("*.py"):
                if f.name.startswith("_") or f.name in excluded_files:
                    continue
                shutil.copy2(f, pkg_dir / f.name)

            # 5. Copy data/schema assets
            for ext in ("*.toml", "*.json", "*.yaml", "*.yml", "*.sql"):
                for f in root.glob(ext):
                    shutil.copy2(f, pkg_dir / f.name)

            # 6. Write README.md and setup.py to staging root
            readme = root / "README.md"
            if readme.exists():
                shutil.copy2(readme, staging / "README.md")
            else:
                (staging / "README.md").write_text("# Agentic Memory\n", encoding="utf-8")

            setup_content = f"""from setuptools import find_packages, setup

setup(
    name="agentic-memory",
    version={version!r},
    description={description!r},
    packages=find_packages(include=["agentic_memory", "agentic_memory.*"]) + ["agentic_memory.migrations"],
    package_data={{
        "agentic_memory": [
            "*.toml",
            "*.json",
            "*.yaml",
            "*.yml",
            "*.sql",
            "*.sh",
            "migrations/*.sql",
        ],
    }},
    include_package_data=True,
    install_requires={install_requires!r},
    extras_require={extras_require!r},
    entry_points={{
        "console_scripts": {console_scripts!r},
    }},
)
"""
            (staging / "setup.py").write_text(setup_content, encoding="utf-8")

            # 7. Run build in staging directory
            build_cmd = [python_bin, "-m", "build", "--wheel", "--no-isolation", "--outdir", str(dist_dir)]
            res = subprocess.run(build_cmd, cwd=str(staging))
            if res.returncode != 0:
                print("[Build] Falling back to pip wheel...")
                pip_cmd = [python_bin, "-m", "pip", "wheel", "--no-deps", "-w", str(dist_dir), "."]
                subprocess.run(pip_cmd, cwd=str(staging), check=True)

        wheels = sorted(dist_dir.glob("*.whl"))
        if not wheels:
            raise RuntimeError(f"No wheel artifacts produced in {dist_dir}")

        print(f"[✓] Built {len(wheels)} wheel(s):")
        for w in wheels:
            print(f"  - {w.name} ({w.stat().st_size:,} bytes)")
            _verify_wheel(w, version, present_subpackages)
        print("[✓] Verification passed: Zero site-packages pollution, runtime packages + migrations present!")
        return wheels[-1]
    finally:
        if tmp_outdir_ctx is not None:
            tmp_outdir_ctx.cleanup()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build and verify namespaced agentic-memory wheel.")
    parser.add_argument(
        "--outdir",
        type=Path,
        default=None,
        help="Output directory for built wheel (defaults to repo dist/, or temp dir when --check is set).",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Build and verify wheel contents (uses a temp dir unless --outdir is passed).",
    )
    args = parser.parse_args()
    build_wheel(outdir=args.outdir, check=args.check)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
