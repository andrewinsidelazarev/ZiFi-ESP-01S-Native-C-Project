@echo off
setlocal
chcp 65001
cd /d "%~dp0"

rem Сначала общая часть: verify_build сверяет и update.sna, а он собирается
rem в Firmware. Путь абсолютный намеренно: при
rem NoDefaultCurrentDirectoryInExePath=1 текущий каталог не входит в поиск
rem команд, и "call build.bat" падает с "не является внутренней командой".
call "%~dp0..\Firmware\build.bat"
if errorlevel 1 exit /b 1

call "%~dp0build.bat"
if errorlevel 1 exit /b 1

python -m unittest discover -s tests -v
if errorlevel 1 exit /b 1

python tools\verify_build.py
if errorlevel 1 exit /b 1

echo Все проверки пройдены.
