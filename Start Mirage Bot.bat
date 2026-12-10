@echo off
cd /d "%~dp0"
python -c "import telegram, aiohttp, cryptography" 2>nul || pip install -r requirements.txt
python bot.py
pause
