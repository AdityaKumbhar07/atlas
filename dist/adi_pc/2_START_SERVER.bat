@echo off
cd /d "%~dp0"
echo === Atlas Win7 LAN Server (port 7420, token: test123) ===
echo Keep this window open while connected. Press Ctrl+C to stop.
echo.
if not exist "config.json" (
    echo ERROR: config.json not found!
    echo Double-click atlas_win7.exe once to create it, or edit config.json in Notepad.
    echo.
    pause
    exit /b 1
)
atlas_win7.exe --serve --port 7420 --token test123 --config "%~dp0config.json"
echo.
echo Server stopped (exit code: %ERRORLEVEL%).
pause
