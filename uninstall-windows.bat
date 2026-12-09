@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo === OM Tether: uninstall ===
echo.
echo This removes:
echo  - the firewall rule "OM Tether live view"
echo  - the Python package olympuswifi
echo  - OM Tether's own data in %LOCALAPPDATA%\OMTether (log and transfer list)
echo.
echo Your transferred photos are NOT touched.
echo.
set /p OK=Continue? (y/n) 
if /i not "%OK%"=="y" exit /b
echo.
echo Removing the firewall rule - answer YES when Windows asks for administrator access.
powershell -NoProfile -Command "Start-Process netsh -Verb RunAs -Wait -ArgumentList 'advfirewall firewall delete rule name=\"OM Tether live view\"'"
call find-python.bat
if defined PY %PY% -m pip uninstall -y --quiet olympuswifi
if exist "%LOCALAPPDATA%\OMTether" rmdir /s /q "%LOCALAPPDATA%\OMTether"
echo.
echo Done. Delete this folder to remove OM Tether completely.
echo Python itself and the packages requests and pillow are left installed,
echo as other programs may use them (remove Python from Windows Settings if you like).
pause
