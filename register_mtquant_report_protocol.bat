@echo off
setlocal
cd /d "%~dp0"
set "HANDLER=%~dp0mtquant_report_launcher.bat"
reg add "HKCU\Software\Classes\mtquant-report" /ve /d "URL:MTQuant Report" /f >nul
reg add "HKCU\Software\Classes\mtquant-report" /v "URL Protocol" /d "" /f >nul
reg add "HKCU\Software\Classes\mtquant-report\shell\open\command" /ve /d "\"%ComSpec%\" /c \"\"%HANDLER%\" \"%%1\"\"" /f >nul
if errorlevel 1 (
  echo Failed to register MTQuant Report protocol.
  exit /b 1
)
echo MTQuant Report no-server launcher registered.
exit /b 0
