@echo off
REM ============================================================
REM  Undermind Desktop Manager - double-click to launch.
REM  Starts the tray app next to this .bat file (undermind-desktop.exe).
REM  Keep it running in background to keep the OAuth token fresh.
REM ============================================================
start "" "%~dp0undermind-desktop.exe"
exit
