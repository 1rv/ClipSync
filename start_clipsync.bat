@echo off
cd /d "%~dp0"
if exist "%USERPROFILE%\scoop\apps\python\current\pythonw.exe" (
    start "" "%USERPROFILE%\scoop\apps\python\current\pythonw.exe" "%~dp0start_clipsync.pyw"
) else (
    start "" pythonw.exe "%~dp0start_clipsync.pyw"
)
