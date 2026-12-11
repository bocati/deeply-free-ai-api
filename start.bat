@echo off
rem Deeply free AI API - one-shot setup and launch.
rem Creates .env (from .env.example), data\, and .venv, installs requirements.txt
rem when a dependency is missing, then runs the proxy with python -m src.main.
setlocal EnableExtensions

cd /d "%~dp0"

echo ==^> Deeply free AI API

rem --- Pick a working Python 3.11+ interpreter -------------------------------
where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python was not found on PATH. Install Python 3.11+ and rerun this script.
  exit /b 1
)
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
  echo [ERROR] Python 3.11 or newer is required. Install it and rerun this script.
  exit /b 1
)
for /f "delims=" %%v in ('python -V 2^>^&1') do echo [OK] Using %%v

rem --- Local configuration ---------------------------------------------------
if not exist ".env" (
  if exist ".env.example" (
    copy /Y ".env.example" ".env" >nul
    echo [OK] Created .env from .env.example
  ) else (
    echo [WARN] .env.example not found; using built-in defaults.
    type NUL > ".env"
  )
) else (
  echo [OK] .env exists
)

if not exist "data" (
  mkdir "data"
  echo [OK] Created data\ directory
) else (
  echo [OK] data\ exists
)

rem --- Virtual environment ---------------------------------------------------
set "VENV_PY=%~dp0.venv\Scripts\python.exe"
if not exist "%VENV_PY%" (
  if exist "%~dp0.venv" (
    echo [WARN] .venv is incomplete; recreating it
    rmdir /S /Q "%~dp0.venv"
  )
  echo [..] Creating virtual environment in .venv
  python -m venv .venv
  if errorlevel 1 (
    echo [ERROR] Failed to create .venv
    exit /b 1
  )
  echo [OK] Created .venv
) else (
  echo [OK] .venv exists
)

if not exist "%VENV_PY%" (
  echo [ERROR] %VENV_PY% is missing
  exit /b 1
)

"%VENV_PY%" -m pip --version >nul 2>nul
if errorlevel 1 (
  echo [..] Bootstrapping pip
  "%VENV_PY%" -m ensurepip --upgrade
)

rem --- Dependencies -----------------------------------------------------------
rem Install when the venv has no record of this requirements.txt, or the file changed.
rem The old `import flask, httpx, dotenv, waitress` probe could not see a dependency
rem added later, and it hardcoded the import names (python-dotenv imports as `dotenv`).
if not exist "requirements.txt" (
  echo [ERROR] requirements.txt is missing; re-download the project.
  exit /b 1
)
set "DEPS_STAMP=%~dp0.venv\.requirements.stamp"
set "REQ_STAMP="
for /f "skip=1 delims=" %%h in ('certutil -hashfile "requirements.txt" SHA256 2^>nul') do (
  if not defined REQ_STAMP set "REQ_STAMP=%%h"
)
set "OLD_STAMP="
if exist "%DEPS_STAMP%" set /p OLD_STAMP=<"%DEPS_STAMP%"
if not defined REQ_STAMP (
  echo [..] Installing dependencies
) else if /I "%REQ_STAMP%"=="%OLD_STAMP%" (
  echo [OK] Dependencies present
) else (
  echo [..] Installing dependencies
)
if defined REQ_STAMP if /I "%REQ_STAMP%"=="%OLD_STAMP%" goto :deps_done
"%VENV_PY%" -m pip install --upgrade pip
if errorlevel 1 (
  echo [ERROR] pip upgrade failed
  exit /b 1
)
"%VENV_PY%" -m pip install -r requirements.txt
if errorlevel 1 (
  echo [ERROR] Dependency installation failed
  exit /b 1
)
if defined REQ_STAMP (
  >"%DEPS_STAMP%" echo %REQ_STAMP%
)
echo [OK] Dependencies installed
:deps_done

rem --- Run --------------------------------------------------------------------
echo ==^> Starting proxy
"%VENV_PY%" -m src.main
exit /b %errorlevel%
