@echo off
rem AIYE local executor: the one entry point for delegating work to claude/codex/cursor/opencode.
rem Installed copy lives in %APPDATA%\npm (already on PATH); source of truth is this file.
"C:\Users\<user>\AppData\Local\Programs\Python\Python314\python.exe" "%~dp0executor.py" %*
