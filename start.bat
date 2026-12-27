@echo off
if not exist "%~dp0runtime\python\pythonw.exe" (
  call "%~dp0install.bat"
  exit /b
)
start "" "%~dp0runtime\python\pythonw.exe" "%~dp0run.pyw" %*
