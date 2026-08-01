@echo off
setlocal
chcp 65001

if not exist "%~dp0build" mkdir "%~dp0build"
cd /d "%~dp0src"

set "SJASM="
if defined SJASMPLUS if exist "%SJASMPLUS%" set "SJASM=%SJASMPLUS%"
if not defined SJASM if exist "C:\z80\zuma\sjasmplus.exe" set "SJASM=C:\z80\zuma\sjasmplus.exe"
rem Этот путь вычисляется из WebDAV Server\src.
if not defined SJASM if exist "..\..\..\ZiFi\sjasmplus.exe" set "SJASM=..\..\..\ZiFi\sjasmplus.exe"
if not defined SJASM (
  where sjasmplus.exe
  if not errorlevel 1 set "SJASM=sjasmplus.exe"
)
if not defined SJASM (
  echo Error: sjasmplus.exe was not found.
  exit /b 1
)

rem Общие Z80-исходники протокола и WC API берём из эталонного проекта.
set "COMMON_FIRMWARE=%~dp0..\..\ZiFi Micro Python\Firmware"
if not exist "%COMMON_FIRMWARE%\src\proto.asm" (
  echo Error: shared sources were not found: %COMMON_FIRMWARE%\src
  exit /b 1
)

"%SJASM%" --inc="%COMMON_FIRMWARE%\src" --sym=..\build\ZIFIWDAV.sym --lst=..\build\ZIFIWDAV.lst main.asm
if errorlevel 1 exit /b 1

echo Built: %~dp0build\ZIFIWDAV.WMF
