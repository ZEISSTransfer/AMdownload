@echo off
setlocal
"%~dp0app\amd-e1fc954b1dcb\.venv\python.exe" -X utf8 -B "%~dp0scripts\launch.py" run %*
set "AMDOWNLOAD_EXIT=%ERRORLEVEL%"
if "%~1"=="" pause
exit /b %AMDOWNLOAD_EXIT%
