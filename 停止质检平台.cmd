@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "qc_python=%~dp0local-platform\.venv-qc\Scripts\python.exe"
if not exist "%qc_python%" exit /b 0
"%qc_python%" "%~dp0local-platform\start_windows.py" --stop
if not errorlevel 1 exit /b 0
if not defined QC_NO_PAUSE pause
exit /b 1
