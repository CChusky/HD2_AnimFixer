@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "PY_EXE="
for /f "delims=" %%I in ('where pythonw 2^>nul') do call :pick_py "%%~I"
if not defined PY_EXE for /f "delims=" %%I in ('where python 2^>nul') do call :pick_py "%%~I"

if not defined PY_EXE (
    echo [ERROR] Python 3.10+ not found in PATH.
    echo [Error] Please install Python 3.10+ with "Add to PATH" checked.
    pause
    exit /b 1
)

if "%~1"=="" (
    start "" "%PY_EXE%" "%~dp0hd2_anim_fix.py" --gui
) else (
    start "" "%PY_EXE%" "%~dp0hd2_anim_fix.py" --gui %*
)
exit /b 0

:pick_py
if defined PY_EXE goto :eof
set "_CAND=%~1"
if not "%_CAND:WindowsApps=%"=="%_CAND%" goto :eof
set "PY_EXE=%_CAND%"
goto :eof
