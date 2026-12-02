#!/usr/bin/env python3
"""Build a self-contained single-file zipapp executable for gemini-herdr-mcp."""

from __future__ import annotations

import os
import shutil
import sys
import zipapp
from pathlib import Path


def resolve_python_shebang() -> str:
    for candidate in ("/opt/homebrew/bin/python3", "/usr/local/bin/python3"):
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate
    found = shutil.which("python3")
    return found or "/usr/bin/env python3"


def build(output_path: Path) -> Path:
    repo_root = Path(__file__).resolve().parents[1]
    src_dir = repo_root / "src"
    output_path.parent.mkdir(parents=True, exist_ok=True)

    def _filter(p: Path) -> bool:
        return "__pycache__" not in p.parts and not p.name.endswith((".pyc", ".pyo"))

    zipapp.create_archive(
        src_dir,
        target=output_path,
        interpreter=resolve_python_shebang(),
        main="gemini_herdr_mcp.cli:main",
        filter=_filter,
        compressed=True,
    )
    os.chmod(output_path, 0o755)
    return output_path


def main() -> int:
    repo_root = Path(__file__).resolve().parents[1]
    targets = [Path(arg).expanduser().resolve() for arg in sys.argv[1:]]
    if not targets:
        targets = [repo_root / "bin" / "gemini-herdr-mcp"]

    for target in targets:
        built = build(target)
        print(f"Built standalone executable: {built} ({built.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
