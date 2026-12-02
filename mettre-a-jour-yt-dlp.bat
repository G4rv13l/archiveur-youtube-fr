@echo off
rem Mise a jour de yt-dlp (a lancer si YouTube refuse les telechargements)
set /p PY=<"%~dp0python.txt"
"%PY%" -m pip install --upgrade "yt-dlp[default]"
pause
