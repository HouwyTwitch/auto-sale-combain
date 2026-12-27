@echo off
chcp 65001 >nul
if /i "%~1"=="/quiet" goto run
echo.
choice /c YN /m "Удалить Auto Sale Combain? (Y - да, N - нет)"
if errorlevel 2 exit /b 0
:run
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\uninstall.ps1"
if /i not "%~1"=="/quiet" pause
