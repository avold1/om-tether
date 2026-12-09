@echo off
rem Finds Python without relying on PATH
set PY=
if exist "%LOCALAPPDATA%\Microsoft\WindowsApps\py.exe" set PY="%LOCALAPPDATA%\Microsoft\WindowsApps\py.exe"
if not defined PY if exist "%LOCALAPPDATA%\Python\bin\python.exe" set PY="%LOCALAPPDATA%\Python\bin\python.exe"
if not defined PY (py --version >nul 2>nul && set PY=py)
if not defined PY (python --version >nul 2>nul && set PY=python)
