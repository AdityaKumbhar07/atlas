@echo off
cd /d "%~dp0"
echo Starting Project Atlas...
".\.venv\Scripts\python.exe" "master_py\main.py"
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo Project Atlas exited with error code %ERRORLEVEL%.
    pause
)
