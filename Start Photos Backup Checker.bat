@echo off
setlocal
cd /d "%~dp0"
title Photos Backup Checker setup

set "PY="
py -3 --version >nul 2>&1 && set "PY=py -3"
if not defined PY python --version >nul 2>&1 && set "PY=python"
if not defined PY (
  echo Python wasn't found. Install it from https://www.python.org/downloads/ and run this again.
  pause
  exit /b 1
)

%PY% -c "import PIL, numpy, tifffile, imagecodecs, tkinter" >nul 2>&1
if errorlevel 1 (
  echo First run: installing the image libraries. This takes a minute or two.
  %PY% -m pip install --user --upgrade pillow numpy tifffile imagecodecs
  if errorlevel 1 (
    echo.
    echo The install failed. The message above says why.
    pause
    exit /b 1
  )
)

echo Photos Backup Checker is running. Keep this window open while you use it.
%PY% photos_backup_checker.py
if errorlevel 1 pause
