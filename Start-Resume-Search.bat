@echo off
rem Starts the resume search service (port 8001) and the HR screen (port 8501), then opens the browser.
cd /d "%~dp0"
start "Resume search - service" /min .venv\Scripts\python.exe -m uvicorn backend.main:app --port 8001
start "Resume search - screen" /min .venv\Scripts\python.exe -m streamlit run frontend\app.py --server.port 8501 --server.headless true
timeout /t 8 /nobreak >nul
start "" http://localhost:8501
