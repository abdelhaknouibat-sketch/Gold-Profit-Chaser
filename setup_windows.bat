@echo off
setlocal enabledelayedexpansion
cd /d "%~dp0"

set "VENV_DIR=%~dp0.venv"
set "VENV_PY=%VENV_DIR%\Scripts\python.exe"

echo ========================================================
echo  Gold Profit Chaser - Windows Setup
echo ========================================================
echo.

REM Locate a suitable Python 3 interpreter to create .venv
set "SYS_PY="
where py >nul 2>&1
if not errorlevel 1 (
  py -3 -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
  if not errorlevel 1 set "SYS_PY=py -3"
)
if not defined SYS_PY (
  where python >nul 2>&1
  if not errorlevel 1 (
    python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)" >nul 2>&1
    if not errorlevel 1 set "SYS_PY=python"
  )
)

if not defined SYS_PY (
  echo [ERROR] Python 3.10 or newer was not found.
  echo Install Python 3.10+ from https://www.python.org/downloads/windows/ and enable "Add python.exe to PATH" and the py launcher.
  pause
  exit /b 1
)

echo [1/5] Using system bootstrap Python:
%SYS_PY% --version

if not exist "%VENV_PY%" (
  echo [2/5] Creating virtual environment in .venv ...
  %SYS_PY% -m venv "%VENV_DIR%"
  if errorlevel 1 (
    echo [ERROR] Failed to create .venv virtual environment.
    pause
    exit /b 1
  )
) else (
  echo [2/5] Existing virtual environment found at .venv
)

echo [3/5] Upgrading pip and installing requirements inside .venv ...
"%VENV_PY%" -m pip install --upgrade pip
if errorlevel 1 (
  echo [ERROR] Failed to upgrade pip in .venv.
  pause
  exit /b 1
)
"%VENV_PY%" -m pip install -r "%~dp0requirements.txt"
if errorlevel 1 (
  echo [ERROR] Dependency installation failed. Check internet connectivity and Python architecture (64-bit Python is required for MetaTrader5).
  pause
  exit /b 1
)

echo [4/5] Verifying GPC imports and MetaTrader5 package inside .venv ...
"%VENV_PY%" -c "import sqlite3, gold_profit_chaser.config, gold_profit_chaser.engine.strategy_engine, gold_profit_chaser.dashboard.server; print('Core GPC modules OK')"
if errorlevel 1 (
  echo [ERROR] Core Gold Profit Chaser module verification failed.
  pause
  exit /b 1
)

"%VENV_PY%" -c "import MetaTrader5 as mt5; print('MetaTrader5 package OK:', getattr(mt5, '__version__', 'installed'))"
if errorlevel 1 (
  echo [ERROR] MetaTrader5 Python package failed to import inside .venv.
  echo Make sure you installed 64-bit Python 3.10-3.13 on Windows.
  pause
  exit /b 1
)

if not exist "%~dp0.env" (
  if exist "%~dp0.env.example" (
    copy /Y "%~dp0.env.example" "%~dp0.env" >nul
    echo [5/5] Created .env from .env.example (optional overrides).
  )
) else (
  echo [5/5] Existing .env preserved.
)

echo.
echo ========================================================
echo  Setup complete!
echo  Next steps:
echo   1. Open MetaTrader 5, log into your broker account, and
echo      make sure XAUUSD is available in Market Watch.
echo   2. Double-click start_dashboard.bat
echo   3. Configure Telegram in the dashboard (encrypted via DPAPI)
echo   4. Click Start to run the real strategy engine.
echo ========================================================
pause
exit /b 0
