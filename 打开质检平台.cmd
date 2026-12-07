@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "qc_python=%~dp0local-platform\.venv-qc\Scripts\python.exe"
if exist "%qc_python%" goto :start
call "%~dp0安装质检平台.cmd"
if errorlevel 1 exit /b 1
:start
"%qc_python%" "%~dp0local-platform\start_windows.py" %*
if not errorlevel 1 exit /b 0
if not defined QC_NO_PAUSE pause
exit /b 1
