@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === OM Tether: install ===
call find-python.bat
if not defined PY (
  echo Python is not installed.
  echo Download it from https://www.python.org/downloads/ ^(Python Install Manager^),
  echo install it, and run this file again.
  pause
  exit /b
)
%PY% --version
echo Installing the required packages ...
%PY% -m pip install --upgrade --quiet olympuswifi requests pillow
for /f "delims=" %%i in ('%PY% -c "import sys;print(sys.executable)"') do set PYEXE=%%i
echo Python: %PYEXE%
echo.
echo Opening the firewall for live view from the camera (192.168.0.10).
echo Answer YES when Windows asks for administrator access.
powershell -NoProfile -Command "Start-Process netsh -Verb RunAs -Wait -ArgumentList 'advfirewall firewall add rule name=\"OM Tether live view\" dir=in action=allow protocol=UDP remoteip=192.168.0.10 program=\"%PYEXE%\"'"
echo.
echo Done. Start OM Tether with start-windows.bat
pause
