@echo off
:: Request Administrator privileges so SendInput works in FiveM / elevated games
net session >nul 2>&1
if %errorlevel% neq 0 (
    powershell -Command "Start-Process -FilePath '%~f0' -Verb RunAs"
    exit /b
)
cd /d "%~dp0"
python fish_bot.py
pause
