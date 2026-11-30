@echo off
setlocal
cd /d "%~dp0"
set "PY=C:\Users\wutong\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
if exist "%PY%" goto run

where py >nul 2>nul
if %errorlevel%==0 goto runpy

echo Python 3 not found. Please install Python and run: pip install -r requirements.txt
pause
goto end

:runpy
py -3 -m avata360.app %*
goto end

:run
"%PY%" -m avata360.app %*

:end
if errorlevel 1 pause
endlocal