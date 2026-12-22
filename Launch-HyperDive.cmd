@echo off
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m hyperdive.cli ui
) else (
    uv run hyperdive ui
)
pause
