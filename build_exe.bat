@echo off
chcp 65001 >nul
cd /d "%~dp0"
if not exist ".venv\Scripts\python.exe" (
    python -m venv .venv || goto :err
    ".venv\Scripts\python.exe" -m pip install -r requirements.txt || goto :err
)
".venv\Scripts\python.exe" make_icon.py || goto :err
".venv\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name UniNetAutoWatcher --icon "%~dp0icon.ico" ^
    --add-data "%~dp0icon.ico;." ^
    --collect-data customtkinter --exclude-module numpy --exclude-module PIL ^
    --distpath . --workpath build --specpath build ^
    gui.py || goto :err
echo.
echo ok: UniNetAutoWatcher.exe
pause
exit /b 0
:err
echo build failed
pause
exit /b 1
