@echo off
rem On the LAPTOP (Windows): open the dashboard full screen in Chrome or Edge kiosk mode.
rem Usage: open_dashboard.bat 10.0.86.11 [port]
set HOST=%1
set PORT=%2
if "%HOST%"=="" set /p HOST=Jetson address: 
if "%PORT%"=="" set PORT=8765
set URL=http://%HOST%:%PORT%/
if exist "%ProgramFiles%\Google\Chrome\Application\chrome.exe" (
  start "" "%ProgramFiles%\Google\Chrome\Application\chrome.exe" --kiosk --user-data-dir="%TEMP%\armstrong-kiosk" %URL%
) else (
  start "" msedge --kiosk %URL% --edge-kiosk-type=fullscreen
)
