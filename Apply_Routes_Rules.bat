@echo off
title SyncSomeShi - Apply Latest Routes Rules
cd /d "%~dp0"
python reorganize.py
echo.
pause

