@echo off
setlocal
cd /d "%~dp0"

python -c "import streamlit, docx, curl_cffi, pandas" 2>nul
if errorlevel 1 (
    echo Installing dependencies ^(first run only^)...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo.
        echo Could not install the dependencies. Make sure Python 3.10+ is installed
        echo and on your PATH, then run:  python -m pip install -r requirements.txt
        pause
        exit /b 1
    )
)

python -m streamlit run streamlit_app.py
pause
