@echo off
setlocal
set "HERE=%~dp0"
set "PYTHONIOENCODING=utf-8"
set "PYTHONUTF8=1"
if not defined ANAMNESIS_DSH_PYTHON set "ANAMNESIS_DSH_PYTHON=python"
if not defined ANAMNESIS_DSH_STATE_DIR if defined LOCALAPPDATA set "ANAMNESIS_DSH_STATE_DIR=%LOCALAPPDATA%\Anamnesis\dsh-ingest"
if defined ANAMNESIS_DSH_STATE_DIR goto withlog
"%ANAMNESIS_DSH_PYTHON%" "%HERE%dsh_sessions.py" %*
exit /b %ERRORLEVEL%
:withlog
if not exist "%ANAMNESIS_DSH_STATE_DIR%" mkdir "%ANAMNESIS_DSH_STATE_DIR%"
set "LOG=%ANAMNESIS_DSH_STATE_DIR%\dsh_sessions.log"
echo [%DATE% %TIME%] start >> "%LOG%"
"%ANAMNESIS_DSH_PYTHON%" "%HERE%dsh_sessions.py" %* >> "%LOG%" 2>&1
set "RC=%ERRORLEVEL%"
echo [%DATE% %TIME%] rc=%RC% >> "%LOG%"
exit /b %RC%
