@echo off
setlocal
chcp 65001 >nul
set "PYTHONUTF8=1"
set "qc_dir=%~dp0local-platform"
set "qc_python=%qc_dir%\.venv-qc\Scripts\python.exe"
set "qc_requirements=%qc_dir%\real-world-data-collection\services\qc\requirements.txt"
where uv >nul 2>nul
if errorlevel 1 goto :use_python
if exist "%qc_python%" goto :uv_install
uv venv --python 3.10 "%qc_dir%\.venv-qc"
if errorlevel 1 goto :failed
:uv_install
"%qc_python%" -c "import sys,struct; sys.exit(0 if sys.version_info[:2] == (3,10) and struct.calcsize('P') == 8 else 'Expected 64-bit Python 3.10.')"
if errorlevel 1 goto :failed
uv pip install --python "%qc_python%" -r "%qc_requirements%"
if errorlevel 1 goto :failed
goto :done

:use_python
if exist "%qc_python%" goto :pip_install
where py >nul 2>nul
if errorlevel 1 goto :try_path
py -3.10 -c "import struct; assert struct.calcsize('P') == 8" >nul 2>nul
if errorlevel 1 goto :try_path
py -3.10 -m venv "%qc_dir%\.venv-qc"
if errorlevel 1 goto :failed
goto :pip_install
:try_path
python -c "import sys,struct; assert sys.version_info[:2] == (3,10) and struct.calcsize('P') == 8" >nul 2>nul
if errorlevel 1 goto :need_python
python -m venv "%qc_dir%\.venv-qc"
if errorlevel 1 goto :failed
:pip_install
"%qc_python%" -c "import sys,struct; sys.exit(0 if sys.version_info[:2] == (3,10) and struct.calcsize('P') == 8 else 'Expected 64-bit Python 3.10.')"
if errorlevel 1 goto :failed
"%qc_python%" -m ensurepip --upgrade
if errorlevel 1 goto :failed
"%qc_python%" -m pip install -r "%qc_requirements%"
if errorlevel 1 goto :failed
:done
echo QC installed. Open the workbench launcher in this folder.
exit /b 0
:need_python
echo Install uv or 64-bit CPython 3.10, then run this file again.
:failed
if not defined QC_NO_PAUSE pause
exit /b 1
