@echo off
setlocal enabledelayedexpansion
rem ============================================================
rem  Trae CN daily check-in - Windows scheduled task wrapper
rem  cd to this dir -> run node checkin.js -> retry on transient
rem  failure -> pass through exit code
rem  NOTE: keep this file ASCII-only to avoid cmd codepage issues
rem ============================================================

cd /d "%~dp0"

rem --- locate Node.js >= 16 (script uses built-in https, no fetch) ---
set "NODE="
for %%N in ("node" "%ProgramFiles%\nodejs\node.exe" "%ProgramFiles(x86)%\nodejs\node.exe") do (
  if not defined NODE (
    "%%~N" -e "process.exit(Number(process.versions.node.split('.')[0])>=16?0:1)" >nul 2>nul
    if !errorlevel! EQU 0 set "NODE=%%~N"
  )
)
if not defined NODE (
  echo [ERROR] Node.js 16 or newer is required but not found.
  echo Please install it from https://nodejs.org and try again.
  echo.
  echo Current default node:
  node -v 2>nul || echo node-not-found-in-PATH
  echo.
  pause
  exit /b 1
)

if not exist logs mkdir logs
echo. >> logs\checkin.log
echo ===== [%DATE:~0,10% %time%] scheduled task started ===== >> logs\checkin.log

rem --- retry only transient failures (exit 2/3); exit 0/1 ends immediately ---
set "WAITS=5 10 15 30 60"
set /a RC=99

for %%W in (%WAITS%) do (
  if !RC! EQU 0 goto :done
  if !RC! EQU 1 goto :done
  "%NODE%" checkin.js >> logs\checkin.log 2>&1
  set /a RC=!errorlevel!
  if !RC! EQU 0 goto :done
  if !RC! EQU 1 goto :done
  if !RC! NEQ 0 (
    echo [RETRY] exit code !RC!, retry in %%W s... >> logs\checkin.log
    timeout /t %%W /nobreak >nul
  )
)

:done
echo ===== [%DATE:~0,10% %time%] done (exit code !RC!) ===== >> logs\checkin.log
exit /b !RC!
