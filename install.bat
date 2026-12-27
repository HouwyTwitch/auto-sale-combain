@echo off
chcp 65001 >nul
title Auto Sale Combain
if not exist "%~dp0scripts\install.ps1" (
  echo.
  echo   Сначала распакуйте архив целиком, затем запустите install.bat из распакованной папки.
  echo   Extract the whole archive first, then run install.bat.
  echo.
  pause
  exit /b 1
)
if /i "%~1"=="/nolaunch" (
  powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1" -NoLaunch
  exit /b
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\install.ps1"
if errorlevel 1 (
  echo.
  pause
  exit /b 1
)
timeout /t 5 >nul
