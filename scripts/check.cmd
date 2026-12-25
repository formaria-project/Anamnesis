@echo off
chcp 65001 >nul
rem Локальная проверка перед пушем: компиляция и тесты (в CI это же идёт на GitHub).
rem Запуск: scripts\check.cmd  (из корня репозитория)
set PY=%~dp0..\.venv\Scripts\python.exe
if not exist "%PY%" set PY=python
cd /d "%~dp0.."
echo == py_compile ==
"%PY%" -m py_compile server\contextd.py server\contextd_mcp.py server\pg_store.py server\memfs.py server\code_understanding.py scripts\ctx_memfs.py sdk\python\anamnesis.py sdk\python\anamnesis_connectors.py ingest\skills_index.py ingest\sessions_index.py ingest\dsh_sessions.py
if errorlevel 1 goto fail
echo == pytest ==
"%PY%" -m pytest tests -q
if errorlevel 1 goto fail
echo == JavaScript SDK ==
node sdk\javascript\test.mjs
if errorlevel 1 goto fail
echo OK: проверки прошли
exit /b 0
:fail
echo FAIL: см. вывод выше
exit /b 1
