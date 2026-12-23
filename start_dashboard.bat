@echo off
setlocal
cd /d "%~dp0"

set "VENV_PY=%~dp0.venv\Scripts\python.exe"

if not exist "%VENV_PY%" (
  echo [ERROR] Virtual environment not found at:
  echo   %VENV_PY%
  echo Run setup_windows.bat first to create .venv and install dependencies.
  pause
  exit /b 1
)

echo [1/3] Checking .venv Python interpreter...
"%VENV_PY%" --version
if errorlevel 1 (
  echo [ERROR] .venv Python interpreter could not be executed.
  pause
  exit /b 1
)

echo [2/3] Verifying required dependencies and GPC modules...
"%VENV_PY%" -c "import sqlite3, gold_profit_chaser.config, gold_profit_chaser.engine.strategy_engine, gold_profit_chaser.dashboard.server; import MetaTrader5; print('Dependencies OK')"
if errorlevel 1 (
  echo [ERROR] Required dependencies or MetaTrader5 are missing/broken inside .venv.
  echo Re-run setup_windows.bat to repair the environment.
  pause
  exit /b 1
)

echo [3/3] Starting Gold Profit Chaser dashboard at http://127.0.0.1:8765 ...
"%VENV_PY%" "%~dp0run_dashboard.py" %*
set "EXIT_CODE=%ERRORLEVEL%"
if not "%EXIT_CODE%"=="0" (
  echo.
  echo [ERROR] Dashboard exited with code %EXIT_CODE%. Review the message above.
  pause
  exit /b %EXIT_CODE%
)
exit /b 0
