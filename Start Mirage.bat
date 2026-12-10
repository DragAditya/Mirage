@echo off
cd /d "%~dp0"
python -c "import rich, questionary, keyring" 2>nul || pip install -r requirements.txt
python app.py
pause
