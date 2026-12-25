@echo off
title SyncSomeShi - Migrate GShots to D: Drive
cd /d "%~dp0"
python migrate.py --interactive
echo.
pause

