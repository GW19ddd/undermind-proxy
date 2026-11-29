#!/usr/bin/env python3
"""Package the two Windows executables into a distributable zip.

undermind-desktop.exe is freshly built from src/ (see windows/build_exe.bat),
undermind-mcp.exe is the unchanged stdio proxy from the deployment dir.
"""
import os
import shutil
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC = Path(r"D:\01-App\01_Dev_Tools\undermind-proxy")
DESKTOP_EXE = ROOT / "src" / "dist" / "undermind_desktop.exe"
OUT = ROOT / "dist"
BUILD = ROOT / "windows" / "build-root"
ZIP = OUT / "undermind-proxy-windows-x64.zip"

EXTRA = ["token.txt.example"]

shutil.rmtree(BUILD, ignore_errors=True)
BUILD.mkdir(parents=True, exist_ok=True)

# Freshly built tray manager (contains single-instance fix)
if not DESKTOP_EXE.is_file():
    raise SystemExit("missing freshly built exe: %s (run windows/build_exe.bat first)" % DESKTOP_EXE)
shutil.copy2(DESKTOP_EXE, BUILD / "undermind-desktop.exe")
print("copied undermind-desktop.exe", DESKTOP_EXE.stat().st_size, "bytes (fresh build)")

# Unchanged stdio proxy
mcp = SRC / "undermind-mcp.exe"
if not mcp.is_file():
    raise SystemExit("missing exe: %s" % mcp)
shutil.copy2(mcp, BUILD / "undermind-mcp.exe")
print("copied undermind-mcp.exe", mcp.stat().st_size, "bytes")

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
