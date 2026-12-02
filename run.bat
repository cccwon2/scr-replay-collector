@echo off
cd /d "%~dp0"
set PYTHONPATH=src
python -m scr_collector watch --once --min-duration 180
pause
