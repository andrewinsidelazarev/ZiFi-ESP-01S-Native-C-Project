@echo off
setlocal
chcp 65001
rem Put all generated files under build.
if not exist "%~dp0build" mkdir "%~dp0build"
cd /d "%~dp0\src"

set "SJASM="
if defined SJASMPLUS if exist "%SJASMPLUS%" set "SJASM=%SJASMPLUS%"
if not defined SJASM if exist "C:\z80\zuma\sjasmplus.exe" set "SJASM=C:\z80\zuma\sjasmplus.exe"
rem This path is resolved from FTP Server\src.
if not defined SJASM if exist "..\..\..\ZiFi\sjasmplus.exe" set "SJASM=..\..\..\ZiFi\sjasmplus.exe"
if not defined SJASM (
  where sjasmplus.exe
  if not errorlevel 1 set "SJASM=sjasmplus.exe"
)
if not defined SJASM (
  echo Error: sjasmplus.exe was not found.
  exit /b 1
)

rem Shared proto.asm and zifi_uart.asm are found through Firmware\src.
"%SJASM%" --inc="%~dp0..\Firmware\src" --sym=..\build\ZIFIFTP.sym --lst=..\build\ZIFIFTP.lst main.asm
if errorlevel 1 exit /b 1

rem Прошивку ESP здесь не собираем. Она общая для всех программ проекта, её
rem скрипты лежат только в Firmware\python_scripts, а установщик собирается
rem один — в Firmware\build\esp_tool.py. Копия в каталоге программы означала бы
rem две прошивки на выбор, а их не бывает.

echo Built: %~dp0build\ZIFIFTP.WMF
echo Прошивка ESP и update.sna: Firmware\build\
