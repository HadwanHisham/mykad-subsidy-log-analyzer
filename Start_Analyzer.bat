@echo off
cd /d "%~dp0"
rem Finds Python, installs the drag-and-drop add-on the first time, then opens the app.
set "PY=py"
set "PYW=pyw"
where py >nul 2>nul
if errorlevel 1 (
  set "PY=%LOCALAPPDATA%\Python\bin\python.exe"
  set "PYW=%LOCALAPPDATA%\Python\bin\pythonw.exe"
)
"%PY%" -c "import tkinterdnd2" 2>nul || "%PY%" -m pip install tkinterdnd2
start "" "%PYW%" analyzer_gui.pyw
