@echo off
cd /d "%~dp0"
rem Use the project venv if it exists, otherwise the normal Python
if exist "venv\Scripts\python.exe" (
    set PY=venv\Scripts\python.exe
) else if exist ".venv\Scripts\python.exe" (
    set PY=.venv\Scripts\python.exe
) else (
    set PY=py
)
echo Starting RiceTrack web app... open http://localhost:8000
%PY% web_app.py
pause
