#!/usr/bin/env python3
"""Package the two Windows executables into a distributable zip."""
import os
import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = Path(r"D:\01-App\01_Dev_Tools\undermind-proxy")
OUT = ROOT / "dist"
BUILD = ROOT / "windows" / "build-root"
ZIP = OUT / "undermind-proxy-windows-x64.zip"

EXES = ["undermind-desktop.exe", "undermind-mcp.exe"]
EXTRA = ["token.txt.example"]

shutil.rmtree(BUILD, ignore_errors=True)
BUILD.mkdir(parents=True, exist_ok=True)

for name in EXES:
    src = SRC / name
    if not src.is_file():
        raise SystemExit("missing exe: %s" % src)
    shutil.copy2(src, BUILD / name)
    print("copied", name, src.stat().st_size, "bytes")

for name in EXTRA:
    shutil.copy2(ROOT / "src" / name, BUILD / name)

shutil.copy2(ROOT / "README.md", BUILD / "README.md")
shutil.copy2(ROOT / "windows" / "start_undermind.bat", BUILD / "start_undermind.bat")

OUT.mkdir(parents=True, exist_ok=True)
if ZIP.exists():
    ZIP.unlink()
with zipfile.ZipFile(ZIP, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
    for f in sorted(BUILD.iterdir()):
        zf.write(f, f.name)

print("===== ZIP CONTENTS =====")
with zipfile.ZipFile(ZIP) as zf:
    for info in zf.infolist():
        print("%10d  %s" % (info.file_size, info.filename))
print("===== DONE =====")
print(ZIP)
