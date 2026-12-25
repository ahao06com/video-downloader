@echo off
setlocal
cd /d "%~dp0"
set "PATH=%~dp0bin;%PATH%"
set "TCL_LIBRARY=runtime/tcl/tcl8.6"
set "TK_LIBRARY=runtime/tcl/tk8.6"
start "" "%~dp0runtime\pythonw.exe" -I "%~dp0launch.py"
