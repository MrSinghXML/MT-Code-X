@echo off
setlocal
cd /d "%~dp0"
echo This accepts the current complete MCP schema as the comparison baseline.
echo Any previous baseline will be archived. Normal downloads never replace it.
choice /c YN /n /m "Accept current schema as baseline? [Y/N] "
if errorlevel 2 exit /b 0
call "%~dp0Download_Latest_Schema.bat" --set-baseline
exit /b %ERRORLEVEL%
