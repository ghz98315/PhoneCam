@echo off
chcp 65001 >nul
title PhoneCam - 手机变电脑摄像头
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [PhoneCam] 未找到 Python。请先安装 Python 3.10 及以上版本，并在安装时勾选 "Add python.exe to PATH"。
  pause
  exit /b 1
)

python -c "import pyvirtualcam, PIL, numpy, qrcode, cryptography" >nul 2>nul
if errorlevel 1 (
  echo [PhoneCam] 首次运行，正在安装依赖 ^(pyvirtualcam / pillow / numpy / qrcode / cryptography^)...
  python -m pip install -q -r requirements.txt
  python -c "import pyvirtualcam, PIL, numpy, qrcode, cryptography" >nul 2>nul
  if errorlevel 1 (
    echo [PhoneCam] 依赖安装失败：请检查网络后重试，或手动执行  python -m pip install -r requirements.txt
    pause
    exit /b 1
  )
)

python run.py %*
if errorlevel 1 pause
