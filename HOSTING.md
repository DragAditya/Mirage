# Hosting the Mirage bot anywhere

The bot is one Python program (`python app.py --server`) that opens a web panel on the port in `$PORT` (8080 by default)
and keeps the Telegram bot running. No `.env` is needed:

1. Start it. The log prints a **setup code**.
2. Open the web address, enter the setup code, your bot token (from @BotFather) and a dashboard password.
3. The panel (and the log) shows a **pairing code**. In Telegram, send your bot `/start 123456`. Done: the bot now answers only you.

If the host gives the app a public https address, the bot uses a Telegram webhook (best for hosts that sleep).
Otherwise it polls Telegram, which works anywhere with internet, even on your own PC.
Set `PUBLIC_URL=https://your-address` if the host doesn't tell the app its address.

## What to check on any host

| Question | Why it matters |
| --- | --- |
| Does it keep running when nobody visits? | A bot that sleeps stops sending mid-campaign |
| Are files kept after a restart? | Otherwise the token, password, owner, accounts and log are lost. Set `TELEGRAM_BOT_TOKEN`, `PANEL_PASSWORD`, `ALLOWED_USER_IDS` and `SECRET_KEY` as environment variables, or point `DATA_DIR` at a persistent disk |
| Are SMTP ports 465/587 open? | Many free hosts block them. If Gmail sign-in fails with "Couldn't connect", use a Brevo or SendGrid API account in the bot instead |

## Prompt you can give Manus (or any AI agent with a server)

> Host this Python app on an always-on server and keep it running after restarts.
> Install with `pip install -r requirements.txt`, save my token with `python app.py --set-token MY_TOKEN`, then keep `python app.py --server` running (use `deploy/mirage.service` with systemd if available).
> It serves a web page on the port in the PORT environment variable (default 8080) and has a health check at /health.
> Keep the `data` folder between restarts (or set DATA_DIR to a persistent folder).
> If the server has a public https address, set the environment variable PUBLIC_URL to it.
> Run `python app.py --pair-code` and give me the line it prints, plus the public URL if there is one.
> Do not share or print the contents of the data folder.

## Docker
```
docker build -t mirage .
docker run -d -p 8080:8080 -v mirage-data:/app/data --restart unless-stopped mirage
```
