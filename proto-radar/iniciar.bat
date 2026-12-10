@echo off
chcp 65001 >nul
cd /d "%~dp0"
set "PY="
where py >nul 2>nul && set "PY=py -3"
if not defined PY where python >nul 2>nul && set "PY=python"
if not defined PY (
  echo No se encontro Python. Instale Python 3.10 o superior desde https://www.python.org/downloads/
  pause
  exit /b 1
)
%PY% radar.py --open %*
if errorlevel 1 pause
