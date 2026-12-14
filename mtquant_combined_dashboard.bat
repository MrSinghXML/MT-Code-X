@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
  powershell.exe -NoLogo -NoProfile -Command "Add-Type -AssemblyName PresentationFramework; [System.Windows.MessageBox]::Show('Run start.bat once to install Python and project dependencies.','MTQuant Combined Dashboard')" >nul 2>nul
  exit /b 1
)
"%PY%" "%~dp0mtquant_combined_dashboard.py"
exit /b %ERRORLEVEL%
