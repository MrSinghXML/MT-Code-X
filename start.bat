@echo off
setlocal
title MT-Code-X
cd /d "%~dp0"

echo ============================================================
echo   MT-Code-X - setup and launch
echo ============================================================
echo.

rem Bootstrap Python and project dependencies on the first run.
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap.ps1"
if errorlevel 1 (
    echo.
    echo Setup did not finish. Read the message above, correct the issue,
    echo and run start.bat again.
    pause
    exit /b 1
)

set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" (
    echo Project Python environment was not created.
    pause
    exit /b 1
)

rem Register the optional mtquant-report:// launcher for the current Windows user.
call "%~dp0register_mtquant_report_protocol.bat"
if errorlevel 1 echo Warning: report protocol registration failed; the dashboard can still run.

echo.
echo Checking the installed MTQuant MCP schema baseline...
"%PY%" "%~dp0schema_audit.py" --startup
if errorlevel 1 echo Warning: schema check failed; the dashboard will still start.

echo.
echo Starting local backend at http://127.0.0.1:8765
echo Keep this window open while using MT-Code-X. Close it to stop the backend.
echo.
start "MT-Code-X Backend" /b "%PY%" "%~dp0mtquant_server.py"

echo Waiting for the backend...
set "READY="
for /l %%I in (1,1,40) do (
    powershell.exe -NoLogo -NoProfile -Command "try { $r=Invoke-WebRequest -UseBasicParsing -TimeoutSec 1 http://127.0.0.1:8765/api/status; if($r.StatusCode -eq 200){ exit 0 } else { exit 1 } } catch { exit 1 }" >nul 2>nul
    if not errorlevel 1 (
        set "READY=1"
        goto :backend_ready
    )
    timeout /t 1 /nobreak >nul
)

echo.
echo Backend did not become ready within 40 seconds.
echo Check the server messages above, then run start.bat again.
pause
exit /b 1

:backend_ready
echo Backend ready. Opening the dashboard...
start "" "%~dp0dashboard.html"
echo.
pause
