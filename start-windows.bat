@echo off
chcp 65001 >nul
cd /d "%~dp0"
call find-python.bat
if not defined PY (
  echo Python is not installed - run install-windows.bat first.
  pause
  exit /b
)
title OM Tether
%PY% omtether.py
pause
