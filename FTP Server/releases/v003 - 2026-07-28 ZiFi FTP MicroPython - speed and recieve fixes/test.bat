@echo off
setlocal
chcp 65001
cd /d "%~dp0"

rem Путь абсолютный намеренно: при NoDefaultCurrentDirectoryInExePath=1
rem текущий каталог не входит в поиск команд, и "call build.bat" падает
rem с "не является внутренней или внешней командой".
call "%~dp0build.bat"
if errorlevel 1 exit /b 1

python -m unittest discover -s tests -v
if errorlevel 1 exit /b 1

python tools\verify_build.py
if errorlevel 1 exit /b 1

echo Все проверки пройдены.
