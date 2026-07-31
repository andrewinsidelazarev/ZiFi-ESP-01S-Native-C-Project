@echo off
setlocal
chcp 65001
cd /d "%~dp0"

rem Сначала общая часть: она даёт update.sna и общие исходники Z80, на которые
rem ссылается сборка ZiFi. Путь абсолютный намеренно: при
rem NoDefaultCurrentDirectoryInExePath=1 текущий каталог не входит в поиск
rem команд, и "call build.bat" падает с "не является внутренней командой".
call "%~dp0..\Firmware\build.bat"
if errorlevel 1 exit /b 1

call "%~dp0build.bat"
if errorlevel 1 exit /b 1

python -m unittest discover -s tests -v
if errorlevel 1 exit /b 1

echo Все проверки пройдены.
