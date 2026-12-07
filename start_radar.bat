@echo off
setlocal
set "RADAR_PYTHON=%~dp0.venv\Scripts\python.exe"
if not exist "%RADAR_PYTHON%" set "RADAR_PYTHON=%~dp0..\AI_Share\.venv\Scripts\python.exe"
if not exist "%RADAR_PYTHON%" (
    echo Install Python dependencies in .venv or set up the neighboring AI_Share virtual environment.
    exit /b 1
)
set "RADAR_SCRIPT=probe_sources.py"
if "%~1"=="" set "RADAR_SCRIPT=server.py"
if /i "%~1"=="serve" set "RADAR_SCRIPT=server.py"
if /i "%~1"=="collect" set "RADAR_SCRIPT=news.py"
if /i "%~1"=="paste" set "RADAR_SCRIPT=news.py"
if /i "%~1"=="news" set "RADAR_SCRIPT=news.py"
if /i "%~1"=="analyze" set "RADAR_SCRIPT=radar_signals.py"
if /i "%~1"=="replay" set "RADAR_SCRIPT=radar_signals.py"
if /i "%~1"=="track" set "RADAR_SCRIPT=radar_signals.py"
if /i "%~1"=="signals" set "RADAR_SCRIPT=radar_signals.py"
if /i "%~1"=="probe" (
    "%RADAR_PYTHON%" "%~dp0probe_sources.py" %2 %3 %4 %5 %6 %7 %8 %9
    exit /b
)
"%RADAR_PYTHON%" "%~dp0%RADAR_SCRIPT%" %*
exit /b %errorlevel%
