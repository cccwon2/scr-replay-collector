@echo off
cd /d "%~dp0"
python -m scr_collector watch --once
pause
