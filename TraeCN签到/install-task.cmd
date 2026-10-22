@echo off
rem ============================================================
rem  Create daily Windows scheduled task (runs as current user)
rem  Usage: right-click "Run as administrator"
rem  Uninstall: schtasks /Delete /TN "TraeCheckin" /F
rem  Inspect:   schtasks /Query /TN "TraeCheckin" /V /FO LIST
rem  Change time below (TASK_TIME). NOTE: keep this file ASCII-only.
rem ============================================================

set "TASK_NAME=TraeCheckin"
set "TASK_TIME=09:07"
set "TASK_CMD=%~dp0run-checkin.cmd"

echo Creating scheduled task %TASK_NAME% (daily at %TASK_TIME%)...
schtasks /Create /TN "%TASK_NAME%" /TR "\"%TASK_CMD%\"" /SC DAILY /ST %TASK_TIME% /F

if errorlevel 1 (
  echo.
  echo [FAILED] Could not create the task.
  echo Make sure Node.js is installed, then right-click and "Run as administrator".
  pause
  exit /b 1
)

echo.
echo [DONE] Scheduled task created: daily check-in at %TASK_TIME%.
echo Run run-checkin.cmd manually once first to verify it works.
pause
