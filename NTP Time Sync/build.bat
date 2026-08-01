@echo off
setlocal
chcp 65001
rem Все результаты сборки складываются в build\: исходники и артефакты не
rem перемешиваются, а каталог целиком выведен из-под git.
if not exist "%~dp0build" mkdir "%~dp0build"
cd /d "%~dp0\src"

set "SJASM="
if defined SJASMPLUS if exist "%SJASMPLUS%" set "SJASM=%SJASMPLUS%"
if not defined SJASM if exist "C:\z80\zuma\sjasmplus.exe" set "SJASM=C:\z80\zuma\sjasmplus.exe"
rem Путь считается от каталога src. Проект лежит на два уровня ниже общей
rem папки WC ("ZiFi Micro Python\FTP Server"), поэтому уровней вверх три.
if not defined SJASM if exist "..\..\..\ZiFi\sjasmplus.exe" set "SJASM=..\..\..\ZiFi\sjasmplus.exe"
if not defined SJASM (
  where sjasmplus.exe
  if not errorlevel 1 set "SJASM=sjasmplus.exe"
)
if not defined SJASM (
  echo Error: sjasmplus.exe was not found.
  exit /b 1
)

rem Общие исходники лежат в соседнем локальном проекте ZiFi Micro Python.
set "COMMON_FIRMWARE=%~dp0..\..\ZiFi Micro Python\Firmware"
if not exist "%COMMON_FIRMWARE%\src\proto.asm" (
  echo Error: shared sources were not found: %COMMON_FIRMWARE%\src
  exit /b 1
)
rem Строки INCLUDE не меняются: sjasmplus сначала ищет рядом, затем в --inc.
"%SJASM%" --inc="%COMMON_FIRMWARE%\src" --sym=..\build\NTPTIME.sym --lst=..\build\NTPTIME.lst main.asm
if errorlevel 1 exit /b 1

echo Built: %~dp0build\NTPTIME.WMF
