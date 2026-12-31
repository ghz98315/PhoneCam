@echo off
chcp 65001 >nul
title PhoneCam - 放行防火墙端口 8765

net session >nul 2>nul
if errorlevel 1 (
  echo 需要管理员权限。请右键此文件，选择「以管理员身份运行」。
  pause
  exit /b 1
)

netsh advfirewall firewall delete rule name="PhoneCam 8765" >nul 2>nul
netsh advfirewall firewall add rule name="PhoneCam 8765" dir=in action=allow protocol=TCP localport=8765 profile=any >nul
if errorlevel 1 (
  echo [失败] 未能添加防火墙规则，请确认当前具备管理员权限。
  pause
  exit /b 1
)
echo [完成] 已放行本机 TCP 8765 端口，手机可访问 PhoneCam 的网页与推流连接。
echo        如果之后改了端口（--port），需要重新以新端口放行。
pause
