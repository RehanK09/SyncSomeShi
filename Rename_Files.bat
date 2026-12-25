@echo off
title SyncSomeShi - Rename Files for Sorter
cd /d "%~dp0"
python rename_tool.py --cli
echo.
pause
