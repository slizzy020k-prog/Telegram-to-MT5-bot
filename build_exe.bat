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
rem A desktop shortcut with the app's icon. The paths go through variables so spaces and quotes are safe.
set "TARGET=%CD%\%EXE%"
powershell -NoProfile -Command "$ErrorActionPreference='Stop'; $d=[Environment]::GetFolderPath('Desktop'); $s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d 'Telegram MT5 Copier.lnk')); $s.TargetPath=$env:TARGET; $s.WorkingDirectory=Split-Path $env:TARGET; $s.IconLocation=$env:TARGET+',0'; $s.Save()"
if errorlevel 1 (echo Could not add the desktop shortcut. Right-click the .exe and choose Send to, Desktop.) else (echo Desktop shortcut added: Telegram MT5 Copier)
pause
exit /b 0

:failed
echo.
echo BUILD FAILED - copy the messages above when asking for help.
pause
exit /b 1
