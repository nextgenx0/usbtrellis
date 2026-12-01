@echo off
rem SPDX-License-Identifier: GPL-3.0-or-later
rem Copyright (c) 2026 usbtrellis contributors
rem usbtrellis test kit. Double-click to run. Installs nothing and needs no administrator rights.
rem   run-tests.cmd          asks before every step that changes anything on the phone
rem   run-tests.cmd --auto   asks nothing and answers No to those steps (same as USBTRELLIS_KIT_AUTO=1)
rem Every step has a time limit and a failing step does not stop the next ones. Everything is written to
rem results\<time>\ and zipped to results\<time>.zip; summary.txt lists each step's outcome and exit code.
setlocal EnableExtensions DisableDelayedExpansion
title usbtrellis test kit
set "KIT_DIR=%~dp0"
set "AUTO="
if /i "%~1"=="--auto" set "AUTO=1"
if /i "%~1"=="/auto" set "AUTO=1"
if defined USBTRELLIS_KIT_AUTO set "AUTO=1"
set "PSEXE=%SystemRoot%\System32\WindowsPowerShell\v1.0\powershell.exe"
if not exist "%PSEXE%" set "PSEXE=powershell.exe"
set "KIT_PS=%KIT_DIR%kit\kit.ps1"
set "DRIVE=%KIT_DIR%helper\console\drive.exe"
set "USBACT=%KIT_DIR%helper\usb-activate\usb_activate.exe"
rem The console prints phone names; make its output UTF-8 whatever the PC's code page is.
set "PYTHONIOENCODING=utf-8"

if not exist "%DRIVE%" goto :not_unpacked
if not exist "%USBACT%" goto :not_unpacked
if not exist "%KIT_PS%" goto :not_unpacked
if not exist "%KIT_DIR%helper\usbtrellis-helper\usbtrellis-helper.exe" goto :not_unpacked

set "STAMP="
for /f "delims=" %%s in ('powershell.exe -NoProfile -NonInteractive -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set "STAMP=%%s"
if not defined STAMP set "STAMP=run-%RANDOM%%RANDOM%"
set "RES=%KIT_DIR%results\%STAMP%"
set "KIT_RES=%RES%"
set "KIT_SUMMARY=%RES%\summary.txt"
set "CHECK_CMD=%RES%\scripts\check.cmd"
set "STEP_CWD=%RES%"
mkdir "%RES%\scripts" 2>nul
if not exist "%RES%\scripts" goto :not_writable
copy /y "%KIT_DIR%kit\*.txt" "%RES%\scripts\" >nul

> "%KIT_SUMMARY%" echo usbtrellis test kit results %STAMP%
if exist "%KIT_DIR%kit\VERSION.txt" type "%KIT_DIR%kit\VERSION.txt" >> "%KIT_SUMMARY%"
if defined AUTO >> "%KIT_SUMMARY%" echo Mode: automatic, no questions, every step that changes the phone answered No
>> "%KIT_SUMMARY%" echo.
>> "%KIT_SUMMARY%" echo Step                                       Result   Exit            Time  Output file

echo ======================================================================
echo  usbtrellis test kit
echo  Results go to: "%RES%"
echo ======================================================================
echo  Before you start: connect the iPhone with a cable, unlock it and keep
echo  it unlocked. If it asks "Trust This Computer?", tap Trust.
echo  Nothing is installed on this PC. Each step stops by itself if it takes
echo  too long. To stop everything, close this window.
echo.

rem ---------------------------------------------------------------- step 0
echo [Step 0] Recording the Windows version, Apple software and related programs (read-only)
set "STEP_NAME=0  system report"
set "STEP_TIMEOUT=90"
set "STEP_OUT=%RES%\0-system.txt"
set "STEP_EXE=kit:sysinfo"
set "STEP_ARGS="
call :ps step
echo.

rem ---------------------------------------------------------------- step 1
echo [Step 1] Screen-capture USB mode switch through libusb-win32 (CHANGES THE PHONE'S USB MODE BRIEFLY)
echo   First a read-only check: can this PC's libusb-win32 filter (installed
echo   earlier by another program, not by this kit) see the phone?
set "STEP_OK_CODES=0 3"
set "STEP_EXE=%USBACT%"
set "STEP_NAME=1a usb_activate --list"
set "STEP_TIMEOUT=60"
set "STEP_OUT=%RES%\1a-usb-list.txt"
set "STEP_ARGS=--list"
call :ps step
set "STEP_OK_CODES="
type "%RES%\1a-usb-list.txt" 2>nul
set "USB_PHONES=-1"
set "CHECK_IN=%RES%\1a-usb-list.txt"
del "%CHECK_CMD%" 2>nul
call :ps usb-check
if exist "%CHECK_CMD%" call "%CHECK_CMD%"
if "%USB_PHONES%"=="1" goto :step1_ask
set "SKIP_WHY=libusb0 could not be used (see 1a-usb-list.txt)"
if "%USB_PHONES%"=="0" set "SKIP_WHY=libusb-win32 filter not present on this PC"
if not "%USB_PHONES%"=="0" if not "%USB_PHONES%"=="-1" set "SKIP_WHY=more than one phone connected; connect only one"
echo   Switch test skipped: %SKIP_WHY%.
>> "%KIT_SUMMARY%" echo 1b usb_activate --enable                    SKIPPED  (%SKIP_WHY%)
goto :step1_done
:step1_ask
echo.
echo   Next: ask the phone, through libusb-win32, to switch into its
echo   screen-capture USB mode. The phone drops off and reconnects. The kit
echo   keeps that mode for about 30 seconds: it checks whether Apple's service
echo   still lists the phone and reads what the phone sends on its capture
echo   interface for 3 seconds (sending nothing). Then it switches back.
echo   Nothing is installed and no data on the phone is touched.
call :ask "Run the switch test now"
if "%ANSWER%"=="Y" goto :step1_run
>> "%KIT_SUMMARY%" echo 1b usb_activate --enable                    SKIPPED  (answered No)
goto :step1_done
:step1_run
echo   Sending the request in 5 seconds.
set "STEP_EXE=%USBACT%"
set "STEP_NAME=1b usb_activate --enable"
set "STEP_TIMEOUT=60"
set "STEP_OUT=%RES%\1b-usb-enable.txt"
set "STEP_ARGS=--enable"
call :ps step
set "CHECK_IN=%RES%\1b-usb-enable.txt"
set "CHECK_LABEL=enable request"
call :ps usb-result
"%PSEXE%" -NoProfile -NonInteractive -Command "Start-Sleep -Seconds 4"
echo   If you can, look now whether Photos or Apple Devices still show the phone.
set "STEP_EXE=%DRIVE%"
set "STEP_NAME=1b1 helper: Apple listing + 3 s relay"
set "STEP_TIMEOUT=120"
set "STEP_OUT=%RES%\1b1-capture-mode.txt"
set "STEP_ARGS=--utility --debug --logdir drive-logs --script scripts\capture-mode.txt"
call :ps step
set "CHECK_IN=%RES%\1b1-capture-mode.txt"
call :ps capture-mode
set "STEP_OK_CODES=0 3"
set "STEP_EXE=%USBACT%"
set "STEP_NAME=1b2 usb_activate --list (in capture mode?)"
set "STEP_TIMEOUT=60"
set "STEP_OUT=%RES%\1b2-usb-list-after-enable.txt"
set "STEP_ARGS=--list"
call :ps step
set "STEP_OK_CODES="
type "%RES%\1b2-usb-list-after-enable.txt" 2>nul
set "STEP_NAME=1b3 system report (USB nodes in capture mode)"
set "STEP_TIMEOUT=90"
set "STEP_OUT=%RES%\1b3-system-after-enable.txt"
set "STEP_EXE=kit:sysinfo"
set "STEP_ARGS="
call :ps step
set "STEP_EXE=%USBACT%"
set "STEP_NAME=1c usb_activate --disable"
set "STEP_TIMEOUT=60"
set "STEP_OUT=%RES%\1c-usb-disable.txt"
set "STEP_ARGS=--disable"
call :ps step
set "CHECK_IN=%RES%\1c-usb-disable.txt"
set "CHECK_LABEL=disable request"
call :ps usb-result
"%PSEXE%" -NoProfile -NonInteractive -Command "Start-Sleep -Seconds 4"
set "STEP_OK_CODES=0 3"
set "STEP_EXE=%USBACT%"
set "STEP_NAME=1c2 usb_activate --list (back to normal?)"
set "STEP_TIMEOUT=60"
set "STEP_OUT=%RES%\1c2-usb-list-after-disable.txt"
set "STEP_ARGS=--list"
call :ps step
set "STEP_OK_CODES="
type "%RES%\1c2-usb-list-after-disable.txt" 2>nul
set "STEP_EXE=%DRIVE%"
set "STEP_NAME=1c3 helper: Apple lists the phone again?"
set "STEP_TIMEOUT=60"
set "STEP_OUT=%RES%\1c3-after-restore.txt"
set "STEP_ARGS=--utility --debug --logdir drive-logs --script scripts\after-restore.txt"
call :ps step
set "CHECK_IN=%RES%\1c3-after-restore.txt"
call :ps restore-wait
echo   Done. If the phone shows anything unusual, unplug it for 5 seconds and plug it back in.
:step1_done
echo.

rem ---------------------------------------------------------------- step 2
echo [Step 2] Control helper checks
set "STEP_EXE=%DRIVE%"
set "STEP_NAME=2a helper devices.list (utility)"
set "STEP_TIMEOUT=60"
set "STEP_OUT=%RES%\2a-discovery.txt"
set "STEP_ARGS=--utility --debug --logdir drive-logs --script scripts\discover.txt"
call :ps step
set "DISC_VERDICT=error"
set "DISC_UDID="
set "CHECK_IN=%RES%\2a-discovery.txt"
del "%CHECK_CMD%" 2>nul
call :ps discover
if exist "%CHECK_CMD%" call "%CHECK_CMD%"
if "%DISC_VERDICT%"=="ok" goto :step2_session
set "SKIP_WHY=the helper could not list phones (see 2a-discovery.txt)"
if "%DISC_VERDICT%"=="none" set "SKIP_WHY=no phone found"
if "%DISC_VERDICT%"=="old_ios" set "SKIP_WHY=the phone's iOS is older than 17.4"
if "%DISC_VERDICT%"=="devmode_off" set "SKIP_WHY=Developer Mode is off on the phone"
echo   Control session skipped: %SKIP_WHY%.
if "%DISC_VERDICT%"=="devmode_off" echo   To turn it on: Settings ^> Privacy ^& Security ^> Developer Mode, then restart the phone.
>> "%KIT_SUMMARY%" echo 2b helper session                          SKIPPED  (%SKIP_WHY%)
goto :finish

:step2_session
echo   Next: a control session with the phone. It only asks questions (device
echo   and screen information) unless you also allow ONE press of the Home
echo   button below (the phone then goes to its Home Screen; nothing else).
call :ask "Also press the Home button once"
set "SESSION_SCRIPT=session-readonly.txt"
if "%ANSWER%"=="Y" set "SESSION_SCRIPT=session-home.txt"
set "STEP_EXE=%DRIVE%"
set "STEP_NAME=2b helper session (%SESSION_SCRIPT%)"
set "STEP_TIMEOUT=180"
set "STEP_OUT=%RES%\2b-session.txt"
set "STEP_ARGS=--udid %DISC_UDID% --transport usb --debug --logdir drive-logs --script scripts\%SESSION_SCRIPT%"
call :ps step
set "CHECK_IN=%RES%\2b-session.txt"
call :ps session

rem ---------------------------------------------------------------- finish
:finish
echo.
del "%CHECK_CMD%" 2>nul
>> "%KIT_SUMMARY%" echo.
>> "%KIT_SUMMARY%" echo Finished %DATE% %TIME%
call :ps zip
echo ======================================================================
type "%KIT_SUMMARY%"
echo ======================================================================
if exist "%RES%.zip" goto :zipped
echo  Could not create the zip. Please send the whole folder instead:
echo  "%RES%"
goto :done
:zipped
echo  All results are in:
echo  "%RES%.zip"
:done
echo.
echo  This contains your phone's name and ID (UDID) and details of this PC.
echo  Share it privately; remove those details before posting it publicly.
echo.
if defined AUTO goto :eof_ok
if exist "%RES%.zip" start "" explorer.exe /select,"%RES%.zip"
pause
:eof_ok
endlocal
exit /b 0

rem ---------------------------------------------------------------- subroutines
:ps
"%PSEXE%" -NoProfile -NonInteractive -Command "& ([scriptblock]::Create([IO.File]::ReadAllText($env:KIT_PS))) %~1"
exit /b %errorlevel%

:ask
set "ANSWER=N"
if defined AUTO goto :ask_auto
choice /C YN /N /T 300 /D N /M "  %~1? Press Y or N (No after 5 minutes): "
if errorlevel 2 exit /b 0
set "ANSWER=Y"
exit /b 0
:ask_auto
echo   %~1? N (automatic mode)
exit /b 0

:not_unpacked
echo This kit is not unpacked completely.
echo Right-click the downloaded zip, choose "Extract All...", open the extracted
echo folder and double-click run-tests.cmd there.
if not defined AUTO pause
exit /b 1

:not_writable
echo Cannot create "%RES%".
echo Move the whole kit folder somewhere you can write to (for example your
echo Desktop or Downloads folder) and run it again.
if not defined AUTO pause
exit /b 1
