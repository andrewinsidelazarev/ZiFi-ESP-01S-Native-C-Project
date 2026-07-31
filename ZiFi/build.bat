@echo off
setlocal
chcp 65001 >nul
rem Build ZiFi: sjasmplus creates build\zifi.bin, then spgbld packs zifi.spg.
cd /d "%~dp0"
if not exist "build" mkdir "build"

set "SJASM="
if defined SJASMPLUS if exist "%SJASMPLUS%" set "SJASM=%SJASMPLUS%"
if not defined SJASM if exist "C:\z80\zuma\sjasmplus.exe" set "SJASM=C:\z80\zuma\sjasmplus.exe"
rem Search for the same sjasmplus binary as the other WC projects.
if not defined SJASM if exist "..\..\ZiFi\sjasmplus.exe" set "SJASM=..\..\ZiFi\sjasmplus.exe"
if not defined SJASM (
  where sjasmplus.exe >nul 2>nul
  if not errorlevel 1 set "SJASM=sjasmplus.exe"
)
if not defined SJASM (
  echo Error: sjasmplus.exe was not found.
  exit /b 1
)

rem Assemble from the project root so incbin/include paths stay unchanged.
rem Shared protocol sources are found through Firmware\src.
"%SJASM%" --nologo --inc="%~dp0..\Firmware\src" zifi.asm
if errorlevel 1 exit /b 1

rem spgbld starts mhmt.exe by name, so add _spg to PATH explicitly.
rem Run from _spg because spgbld.ini paths are relative to that directory.
set "PATH=%~dp0_spg;%PATH%"
cd /d "%~dp0_spg"
"%~dp0_spg\spgbld.exe" -b spgbld.ini ..\build\zifi.spg
if errorlevel 1 exit /b 1

rem Прошивку ESP здесь не собираем. Она общая для всех программ проекта, её
rem скрипты лежат только в Firmware\python_scripts, а установщик собирается
rem один — в Firmware\build\esp_tool.py. Копия в каталоге программы означала бы
rem две прошивки на выбор, а их не бывает.

echo Built: %~dp0build\zifi.spg
echo Прошивка ESP: Firmware\build\esp_tool.py
