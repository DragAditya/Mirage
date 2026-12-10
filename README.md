# Mirage

Send personalised emails to a list of people, one at a time, from your phone, your terminal or a server.

Give Mirage a spreadsheet, a Word file, a PDF or just a pasted list. It finds every email address, fills each person's details into your template (`Hi {Company} team`), lets you preview every email and send a test to yourself, and then sends them slowly, with live progress. Anyone you've already emailed is skipped, so nobody gets the same mail twice.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/DragAditya/Mirage)
[![Deploy to Koyeb](https://www.koyeb.com/static/images/deploy/button.svg)](https://app.koyeb.com/deploy?type=git&repository=github.com/DragAditya/Mirage&branch=main&name=mirage&builder=dockerfile&ports=8080;http;/)

---

## Three ways to use it

| | What it is | Start it with |
| --- | --- | --- |
| **Telegram bot** | Control everything from Telegram: upload a file, preview, send, pause, stop. Also opens a small web dashboard. | `python bot.py` |
| **Terminal app** | An interactive menu in your terminal with a live progress screen. | `python app.py` |
| **Command line** | One command for scripts and power users. | `python mirage.py contacts.xlsx --template template.txt` |

All three use the same engine, template and sent log.

## Quick start on your computer (Windows)

1. Install [Python 3.10 or newer](https://www.python.org/downloads/). Tick **Add Python to PATH** during install.
2. [Download this repo as a ZIP](https://github.com/DragAditya/Mirage/archive/refs/heads/main.zip) and unzip it.
3. Double-click **Start Mirage Bot.bat** for the Telegram bot, or **Start Mirage.bat** for the terminal app. The first run installs what it needs.

On Mac or Linux:
```bash
pip install -r requirements.txt
python bot.py      # or: python app.py
```

### First run of the Telegram bot
1. In Telegram, open **@BotFather**, send `/newbot`, and copy the token it gives you.
2. Paste the token when Mirage asks. It's saved, so you're asked only once.
3. Mirage shows a 6-digit pairing code. Send your bot `/start 123456`. From now on it answers only you.

## Deploy to a server

Click a button above, or run it on any host that can run Python or Docker (Render, Koyeb, Railway, Fly.io, a VPS, Manus).

1. Deploy. The server log shows a line like `Web panel setup code: D2A1FFBA`.
2. Open your app's web address. Enter the setup code, your bot token and a dashboard password.
3. The dashboard shows a pairing code. Send it to your bot: `/start 123456`.

Mirage picks the right mode by itself. With a public https address it uses a Telegram webhook, so hosts that sleep wake up when you message the bot. Without one it polls Telegram, which works anywhere.

### Before you pick a free host

| Check | Why |
| --- | --- |
| **Are email ports open?** | Many free hosts, Render's free plan included, block SMTP ports 465 and 587. Gmail won't connect there. Add a **Brevo** account in the bot instead: it sends over HTTPS, and its free plan allows 300 emails a day. |
| **Does it sleep?** | Render's free plan sleeps after 15 minutes with no visitors. A long campaign can stop half-way. Keep campaigns short or use a paid, always-on plan. |
| **Are files kept?** | Some free hosts wipe files on restart, and with them your token, password, pairing and log. Set the environment variables below to keep your setup. Mirage also sends you the log after every campaign, and you can import it back. |

More detail, plus a prompt you can give an AI agent like Manus, is in [HOSTING.md](HOSTING.md).

### Optional environment variables

You don't need any of these. Use them on hosts that wipe files, or to skip the setup page.

| Variable | What it does |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather |
| `PANEL_PASSWORD` | Dashboard password |
| `ALLOWED_USER_IDS` | Your Telegram user ID (get it from @userinfobot), so you don't need to pair |
| `SECRET_KEY` | Encrypts logins you add in Telegram. Set any long random text and don't change it |
| `BREVO_API_KEY` + `FROM_EMAIL` | A ready-made sending account |
| `PUBLIC_URL` | Your app's https address, if the host doesn't provide it |
| `DATA_DIR` | Where Mirage keeps its files (point it at a persistent disk) |

## Using the Telegram bot

1. **Accounts → Add account.** Pick how you send:

   | Option | You need | Works on free hosts |
   | --- | --- | --- |
   | Gmail, Outlook, Yahoo, Zoho, any SMTP | An [app password](https://myaccount.google.com/apppasswords) (not your normal password) | Often blocked |
   | Brevo API | A free [Brevo](https://www.brevo.com) account, a verified sender and an API key | Yes |
   | SendGrid API | An API key with Mail Send access | Yes |

   The bot deletes the message with your password from the chat straight away, checks it works, then stores it encrypted.
2. **New campaign.** Send a file (`.xlsx`, `.csv`, `.docx`, `.pdf`, `.txt`, `.html`) or paste lines like `Ambak, info@ambak.com, https://ambak.com`.
3. **Review.** See who'll get it. Already-emailed people are marked and skipped. Leave anyone out if you want.
4. **Email.** Use your saved template or send a new one.
5. **Preview.** Page through every personalised email with ◀ ▶.
6. **Test**, then **Send.** A live card shows progress, sent and failed counts, and the countdown to the next email, with **Pause**, **Resume** and **Stop**.

Commands: `/start` `/new` `/status` `/log` `/accounts` `/settings` `/cancel` `/help`

## Writing the email

A template is a text file. The first line is the subject, then a blank line, then the body:

```text
Subject: Quick question for {Company}

Hi {Company} team,

I came across {Website} and ...
```

Anything in `{curly brackets}` is filled in from the matching column of your file. Capitals and spaces don't matter, so `{outreach status}` matches a column called "Outreach status". These always work, even for PDFs:

| Placeholder | Example |
| --- | --- |
| `{email}` | info@ambak.com |
| `{domain}` | ambak.com |
| `{Company}` | the Company column, or a guess from the domain ("Ambak") |
| `{Website}` | the Website column, or https://ambak.com |

If someone's row has no value for a placeholder, they're skipped and listed, so nobody receives `Hi {Company} team`.

## Terminal app and command line

`python app.py` signs you in (app password, Google sign-in, SMTP key or HTTPS API key), remembers you in your system's secure credential store, and walks you through the same steps as the bot, with a live progress screen.

`python mirage.py` is the same engine as one command:

```bash
python mirage.py contacts.xlsx --extract-only                      # list the emails found
python mirage.py contacts.xlsx --template template.txt             # preview, nothing sent
python mirage.py contacts.xlsx --template template.txt --test-to me@gmail.com
python mirage.py contacts.xlsx --template template.txt --send      # asks you to type SEND
```

Options: `--attach file.pdf`, `--exclude donotmail.txt`, `--only-domain ambak.com`, `--delay 45`, `--max 30`, `--allow-missing`. The command line reads its login from a `.env` file (see `.env.example`).

## How it keeps you safe

**Your email reputation**
- One email per person, never a group email. Nobody sees anyone else's address.
- A gap of about 45 seconds between emails, randomised, so you look less like a spammer. You can change it in settings.
- A sent log, so re-running a campaign never emails anyone twice.

**Your accounts**
- Only paired Telegram accounts can use the bot. Pairing needs a one-time code that appears only where Mirage runs, and the code changes after 5 wrong tries.
- The dashboard password is hashed with scrypt. Wrong passwords lock you out for 15 minutes after 5 tries, and cross-site requests are blocked.
- The Telegram webhook uses a secret path and Telegram's secret-token header.
- Passwords and API keys are stored encrypted (bot) or in Windows Credential Manager or the macOS Keychain (terminal app). They're never printed or logged.
- Uploaded files are read in a temporary folder and deleted straight away.

## Use it responsibly

Email people you have a real reason to contact, keep the list small and personal, and stop when someone asks you to. Bulk unsolicited email breaks most providers' terms and anti-spam laws in many countries, and gets your account blocked.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `Login rejected` with Gmail | Use a 16-character [App Password](https://myaccount.google.com/apppasswords), not your normal password. 2-Step Verification must be on. |
| `Couldn't connect` on a server | The host blocks SMTP. Use a Brevo or SendGrid API account. |
| The bot doesn't reply | Check that the server is running. On a free host it may be waking up: wait a minute. Check the log for errors. |
| "This bot is private" | You're not paired. Send `/start CODE` with the code from the log or dashboard, or set `ALLOWED_USER_IDS`. |
| Emails land in spam | Send fewer, more personal emails. Use your real name. With Brevo or SendGrid, verify your domain. |
| `File not found` on the command line | Put the file in the Mirage folder and use its exact name in quotes. |

## Project files

| File | What it does |
| --- | --- |
| `bot.py` | Telegram bot |
| `web.py` | Web dashboard, webhook and bot runner |
| `app.py` | Interactive terminal app |
| `mirage.py` | Engine: reads files, finds emails, fills templates, sends. Also the command-line tool |
| `template.txt` | Your email template |
| `render.yaml`, `Dockerfile`, `Procfile` | Deployment settings for Render, Docker hosts and Procfile hosts |
| `HOSTING.md` | Hosting guide and a prompt for AI agents |
