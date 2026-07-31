@echo off
setlocal
chcp 65001
cd /d "%~dp0\src"

set "SJASM="
if defined SJASMPLUS if exist "%SJASMPLUS%" set "SJASM=%SJASMPLUS%"
if not defined SJASM if exist "C:\z80\zuma\sjasmplus.exe" set "SJASM=C:\z80\zuma\sjasmplus.exe"
if not defined SJASM if exist "..\..\ZiFi\sjasmplus.exe" set "SJASM=..\..\ZiFi\sjasmplus.exe"
if not defined SJASM (
  where sjasmplus.exe
  if not errorlevel 1 set "SJASM=sjasmplus.exe"
)
if not defined SJASM (
  echo Error: sjasmplus.exe was not found.
  exit /b 1
)

"%SJASM%" --sym=..\ZIFIFTP.sym --lst=..\ZIFIFTP.lst main.asm
if errorlevel 1 exit /b 1

"%SJASM%" --sym=..\update.sym --lst=..\update.lst update.asm
if errorlevel 1 exit /b 1

rem Бандл прошивки собирается здесь же намеренно. Раньше esp_tool.py
rem пересобирался руками: правка python_scripts проходила тесты, а на плату
rem уезжала прошлая прошивка — тот же молчаливый провал, что и устаревший
rem бинарник после сборки. Теперь исходники и заливаемый бандл не расходятся.
python "%~dp0tools\build_esp_tool.py"
if errorlevel 1 exit /b 1

echo Built: %~dp0ZIFIFTP.WMF
echo Built: %~dp0update.sna
echo Built: %~dp0esp_tool.py
