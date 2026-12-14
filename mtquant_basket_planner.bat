@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  echo Run start.bat once to install Python and project dependencies.
  pause
  exit /b 1
)
"%PY%" "%~dp0mtquant_basket_planner.py" %*
exit /b %ERRORLEVEL%
