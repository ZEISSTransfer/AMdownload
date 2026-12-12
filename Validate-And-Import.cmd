@echo off
setlocal
"%~dp0app\amd-e1fc954b1dcb\.venv\python.exe" -X utf8 -B "%~dp0scripts\validate_audio.py" --import --fetch-quality %*
set "AMDOWNLOAD_EXIT=%ERRORLEVEL%"
echo.
if "%~1"=="" pause
exit /b %AMDOWNLOAD_EXIT%
