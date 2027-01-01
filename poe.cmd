@echo off
if not exist "%~dp0.venv\Scripts\poe.exe" (
  echo Poe is missing. Run ./code --no-open first. 1>&2
  exit /b 1
)
"%~dp0.venv\Scripts\poe.exe" %*
exit /b %errorlevel%
