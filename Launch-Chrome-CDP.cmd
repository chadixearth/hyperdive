@echo off
rem Optional launcher to open Google Chrome with local DevTools Protocol (port 9222)
rem so HyperDive's browser_action tool gets instant multi-tab URL + DOM control.
set "CHROME=%ProgramFiles%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" set "CHROME=%ProgramFiles(x86)%\Google\Chrome\Application\chrome.exe"
if not exist "%CHROME%" (
    echo Google Chrome not found in standard Program Files locations.
    pause
    exit /b 1
)
start "" "%CHROME%" --remote-debugging-port=9222 --user-data-dir="%LOCALAPPDATA%\HyperDive\ChromeCDP"
