@echo off
rem ERP search - web mode (opens http://127.0.0.1:8765 in the default browser)
cd /d "%~dp0"
for %%f in ("%~dp0ERP*.exe") do start "" "%%f" --web
