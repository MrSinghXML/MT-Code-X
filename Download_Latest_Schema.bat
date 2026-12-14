@echo off
setlocal
cd /d "%~dp0"
title mtQuant - Download Latest Schema
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo Run start.bat once to install Python and project dependencies.
    pause
    exit /b 1
)
"%PY%" -c "import flask, flask_cors" >nul 2>nul
if errorlevel 1 (
    echo Project dependencies are missing. Run start.bat first.
    pause
    exit /b 1
)
"%PY%" "%~dp0schema_audit.py" %*
set "RESULT=%ERRORLEVEL%"
echo.
pause
exit /b %RESULT%
