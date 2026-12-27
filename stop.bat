@echo off
chcp 65001 >nul
if not exist "%~dp0runtime\python\python.exe" exit /b 0
"%~dp0runtime\python\python.exe" "%~dp0run.pyw" --stop
if errorlevel 1 (
  echo Не удалось остановить программу.
  exit /b 1
)
echo Программа остановлена.
