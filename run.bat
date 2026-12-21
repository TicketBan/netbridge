@echo off
rem Runs NetBridge from source on Windows. Needs Python 3.10 or newer from python.org.
cd /d "%~dp0"
if exist ".venv\Scripts\pythonw.exe" goto run
echo NetBridge: preparing the environment (first run only)...
py -3 -m venv .venv || python -m venv .venv || (echo Python 3.10 or newer was not found. & pause & exit /b 1)
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt || (pause & exit /b 1)
:run
start "" ".venv\Scripts\pythonw.exe" app.py
