#!/usr/bin/env python3
"""Build the installable Blender add-on zip in dist/."""

from __future__ import annotations

import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addon" / "openui_blender"
DIST = ROOT / "dist"
ZIP = DIST / "openui_blender_addon.zip"


def main() -> None:
    DIST.mkdir(exist_ok=True)
    if ZIP.exists():
        ZIP.unlink()
    with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(ADDON.rglob("*")):
            if path.is_dir() or "__pycache__" in path.parts or path.suffix in {".pyc", ".pyo"}:
                continue
            archive.write(path, Path("openui_blender") / path.relative_to(ADDON))
    print(ZIP)


if __name__ == "__main__":
    main()
