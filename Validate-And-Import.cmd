@echo off
"%~dp0app\amd-e1fc954b1dcb\.venv\python.exe" -B "%~dp0scripts\validate_audio.py" --import --fetch-quality
echo.
pause
