@echo off
cd /d "%~dp0"
echo === Atlas Win7 Offline Scan ===
echo Using: %~dp0config.json
echo Output: %~dp0snap.jsonl.gz
echo.
if not exist "config.json" (
    echo ERROR: config.json not found!
    echo Double-click atlas_win7.exe once to create it, or edit config.json in Notepad.
    echo.
    pause
    exit /b 1
)
atlas_win7.exe --offline-scan --config "%~dp0config.json" --out "%~dp0snap.jsonl.gz"
echo.
echo Exit code: %ERRORLEVEL%
pause
