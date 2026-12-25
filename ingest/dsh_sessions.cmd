@echo off
chcp 65001 >nul
rem Инкрементальный индексатор истории чатов DSH в память Anamnesis.
rem Запускается планировщиком (задача DshSessionsIndex) и вручную.
set PY=%~dp0..\.venv\Scripts\python.exe
set SCRIPT=%~dp0dsh_sessions.py
set PYTHONIOENCODING=utf-8
set LOG=%~dp0dsh_sessions.log
echo [%DATE% %TIME%] start >> "%LOG%"
"%PY%" "%SCRIPT%" %* >> "%LOG%" 2>&1
echo [%DATE% %TIME%] rc=%ERRORLEVEL% >> "%LOG%"
