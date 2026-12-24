@echo off
setlocal
cd /d "%~dp0"
rem Usage: build_exe.bat          (one-folder build, recommended)
rem        build_exe.bat onefile  (single .exe)
set "ONEFILE="
if /i "%~1"=="onefile" set "ONEFILE=1"

if not exist .venv-build\Scripts\python.exe (
    py -3.12 -m venv .venv-build || python -m venv .venv-build || goto :failed
)
set "PY=.venv-build\Scripts\python.exe"
"%PY%" -m pip install --upgrade pip || goto :failed
"%PY%" -m pip install -r requirements.txt pyinstaller || goto :failed
"%PY%" -m PyInstaller --noconfirm --clean copier_dashboard.spec || goto :failed

set "EXE=dist\TelegramMT5Copier\TelegramMT5Copier.exe"
if defined ONEFILE set "EXE=dist\TelegramMT5Copier.exe"

rem Self-test uses a throwaway data folder so it never touches your real files.
set "COPIER_DATA_DIR=%CD%\build\selftest"
start "" /wait "%EXE%" --selftest
set "RESULT=%ERRORLEVEL%"
type "build\selftest\selftest.txt"
if not "%RESULT%"=="0" goto :failed

echo.
echo BUILD OK: %EXE%
pause
exit /b 0

:failed
echo.
echo BUILD FAILED - copy the messages above when asking for help.
pause
exit /b 1
