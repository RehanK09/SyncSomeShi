@echo off
cd /d "%~dp0"
start "" pythonw.exe -m app.dashboard --app
exit
