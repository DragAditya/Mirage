<p align="center"><img src="assets/logo.svg" alt="Mirage logo" width="120"></p>

<h1 align="center">Mirage</h1>

<p align="center">Send personalised emails to a list of people, one at a time, from Telegram, your terminal or a server.</p>

Give Mirage a spreadsheet, a Word file, a PDF or just a pasted list. It finds every email address, fills each person's details into your template (`Hi {Company} team`), lets you preview every email and send a test to yourself, and then sends them slowly, with live progress. Anyone you've already emailed is skipped, so nobody gets the same mail twice.

[![Deploy to Render](https://render.com/images/deploy-to-render-button.svg)](https://render.com/deploy?repo=https://github.com/DragAditya/Mirage)
[![Deploy to Koyeb](https://www.koyeb.com/static/images/deploy/button.svg)](https://app.koyeb.com/deploy?type=git&repository=github.com/DragAditya/Mirage&branch=main&name=mirage&builder=dockerfile&ports=8080;http;/)

---

## Features

- **Any contact file**: Excel, CSV, Word, PDF, text, HTML, or a pasted list. Duplicates and fake addresses are dropped.
- **Personal emails**: `{Company}`, `{Website}`, `{email}` or any column from your file, filled in per person.
- **Safe sending**: preview, test mail, one email at a time about 45 seconds apart, never the same person twice.
- **Telegram control**: upload, preview, send, pause, resume and stop from your phone. Dashboard and About buttons built in.
- **Many ways to send**: Sign in with Google (Gmail API, works on free hosts), Gmail, Outlook, Yahoo, Zoho or any SMTP with an app password, Brevo or SendGrid.
- **Runs anywhere**: your PC, Manus, Render, Koyeb, Docker. Free hosts that wipe files keep everything in an encrypted backup in your Telegram chat.
- **Private by design**: only your Telegram account can use the bot; passwords and codes are deleted from the chat and stored encrypted.

## How it works

Run one program, `python app.py`. On your computer it opens an interactive menu **and** starts your Telegram bot in the background, so you can run campaigns from the terminal or from your phone, at the same time, with the same email login, template and sent log. On a server it runs the Telegram bot and a small web dashboard, 24/7.

| You run | You get |
| --- | --- |
| `python app.py` on your PC | Terminal menu + Telegram bot while it's open |
| `python app.py --server` (or any server, Manus, Docker) | Telegram bot + web dashboard, always on |
| `python mirage.py ...` | One-line command for scripts |

## Quick start on your computer (Windows)

1. Install [Python 3.10 or newer](https://www.python.org/downloads/). Tick **Add Python to PATH** during install.
2. [Download Mirage as a ZIP](https://github.com/DragAditya/Mirage/archive/refs/heads/main.zip) and unzip it.
3. Double-click **Start Mirage.bat**. The first run installs what it needs.

On Mac or Linux: `pip install -r requirements.txt` then `python app.py`.

### What happens on the first run
1. **Connect Telegram (optional).** In Telegram open **@BotFather**, send `/newbot`, copy the token and paste it. Or choose *Skip* and add it later from the menu.
2. **Pair your Telegram.** The top of the screen shows `send it /start 123456`. Send that to your bot. From then on it answers only you.
3. **Sign in to your email.** For Gmail use an [App Password](https://myaccount.google.com/apppasswords). This one login is used by the terminal and the bot.

The bot replies to every message. If it isn't paired yet, it tells you how to pair.

## Run it 24/7

### Manus Cloud Computer (recommended)
Manus gives you an always-on Ubuntu machine. Paste this to Manus, with your token from @BotFather:

> Set up https://github.com/DragAditya/Mirage on my cloud computer so it runs 24/7 and starts again after a reboot.
> Clone it to /opt/mirage and run `pip install -r requirements.txt`.
> Save my Telegram bot token with: `python3 /opt/mirage/app.py --set-token MY_TOKEN_HERE`
> Install `deploy/mirage.service` as a systemd service (instructions are at the top of that file) and start it.
> If systemd isn't available, keep `python3 /opt/mirage/app.py --server` running with a process manager such as supervisor or pm2, restarting on failure and on boot.
> Then run `python3 /opt/mirage/app.py --pair-code` and tell me the line it prints.

Send the printed `/start 123456` to your bot and you're done. If a Gmail app password won't connect from there, use **Sign in with Google** in the bot (see below).

### One-click hosts
The buttons at the top deploy to Render or Koyeb. Any host that runs Python or Docker works (Railway, Fly.io, a VPS): the start command is `python app.py --server`.

1. Deploy. The server log shows `Web panel setup code: D2A1FFBA`.
2. Open your app's address. Enter the setup code, your bot token and a dashboard password.
3. Send the pairing code from the dashboard to your bot.

With a public https address Mirage uses a Telegram webhook, so hosts that sleep wake up when you message the bot. Without one it polls Telegram, which works anywhere.

**Run only one copy per bot.** If the same bot runs on your PC and a server at the same time, Telegram splits your messages between them and the bot seems to ignore you. Mirage warns you when it detects this. Close the app on your PC while the server copy is running.

### Before you pick a free host

| Check | Why |
| --- | --- |
| **Are email ports open?** | Many free hosts, Render's free plan included, block SMTP ports 465 and 587, so Gmail app passwords can't connect. Use **Sign in with Google** in the bot instead: it sends through the Gmail API over HTTPS, free. |
| **Does it sleep?** | Render's free plan sleeps after 15 minutes with no visitors. A long campaign can stop half-way. Keep campaigns short or use a paid, always-on plan. |
| **Are files kept?** | Some free hosts, Render's free plan included, wipe files on every restart. Mirage handles this: it saves everything (pairing, email login, settings, template, sent log) as one **encrypted, pinned file in your Telegram chat**, and brings it back after a restart. This needs `SECRET_KEY` (Render makes one for you) and `ALLOWED_USER_IDS`. Don't unpin or delete that file. |

More detail, plus a prompt you can give an AI agent like Manus, is in [HOSTING.md](HOSTING.md).

### Optional environment variables

You don't need any of these. Use them on hosts that wipe files, or to skip the setup page.

| Variable | What it does |
| --- | --- |
| `TELEGRAM_BOT_TOKEN` | Bot token from @BotFather |
| `PANEL_PASSWORD` | Dashboard password |
| `ALLOWED_USER_IDS` | Your Telegram user ID (get it from @userinfobot). Skips pairing, and lets Mirage find its backup after a restart |
| `SECRET_KEY` | Encrypts logins you add in Telegram. Set any long random text and don't change it |
| `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GOOGLE_REFRESH_TOKEN`, `FROM_EMAIL` | Your Google sign-in, so free hosts that wipe files never forget it. The bot gives you these values after you sign in |
| `BREVO_API_KEY` or `SENDGRID_API_KEY` + `FROM_EMAIL` | A sending account through Brevo or SendGrid |
| `PUBLIC_URL` | Your app's https address, if the host doesn't provide it |
| `DATA_DIR` | Where Mirage keeps its files (point it at a persistent disk) |
| `TELEGRAM_BACKUP` | `1` to keep the encrypted Telegram backup on any host, `0` to turn it off. On by default on Render's free plan |

Server helpers: `python app.py --set-token TOKEN` saves the bot token, `python app.py --pair-code` prints the pairing code.

## Using the Telegram bot

1. **Accounts → Add account.** Pick how you send:

   | Option | You need | Works on free hosts |
   | --- | --- | --- |
   | **Sign in with Google** | A free Google Cloud "app", made once in about 10 minutes (the bot walks you through it). No password | Yes |
   | Gmail, Outlook, Yahoo, Zoho, any SMTP | An [app password](https://myaccount.google.com/apppasswords) (not your normal password) | Often blocked |
   | Brevo API | A free [Brevo](https://www.brevo.com) account, a verified sender and an API key | Yes |
   | SendGrid API | An API key with Mail Send access | Yes |

   The bot deletes any message with a password, key or sign-in code from the chat straight away, checks it works, then stores it encrypted.
2. **New campaign.** Send a file (`.xlsx`, `.csv`, `.docx`, `.pdf`, `.txt`, `.html`) or paste lines like `Ambak, info@ambak.com, https://ambak.com`.
3. **Review.** See who'll get it. Already-emailed people are marked and skipped. Leave anyone out if you want.
4. **Email.** Use your saved template or send a new one.
5. **Preview.** Page through every personalised email with ◀ ▶.
6. **Test**, then **Send.** A live card shows progress, sent and failed counts, and the countdown to the next email, with **Pause**, **Resume** and **Stop**.

**Commands**

| Command | What it does |
| --- | --- |
| `/start` | Main menu |
| `/new` | Start a campaign |
| `/status` | Live progress |
| `/pause` `/resume` `/stop` | Control the campaign that's sending |
| `/template` | See or replace your email template |
| `/testmail [address]` | Send a short test email to check your account |
| `/stats` | Emails sent today, in the last 7 days and in total |
| `/log` | Download the sent log (and import one back) |
| `/accounts` | Sign in, switch or remove email accounts |
| `/settings` | All settings (below) |
| `/dashboard` | Link to the web dashboard |
| `/backup` | Save the encrypted backup to your chat now |
| `/id` | Your Telegram user ID (works for anyone) |
| `/ping` | Check the bot is alive, and its uptime |
| `/about` | Version, where it runs, sending account |
| `/help` | Everything Mirage can do |
| `/cancel` | Cancel what you're doing |

**Settings** (`/settings`)

| Setting | What it does |
| --- | --- |
| Gap between emails | 15–90 seconds, randomised a little. Slower looks less like spam |
| Max per campaign | 10–100. The rest wait for the next campaign |
| Daily limit | Off, 20, 50 or 100 a day. Sending stops when it's reached and carries on tomorrow |
| Name shown, Reply-to | How your emails appear and where replies go |
| Signature | Added to the end of every email |
| Opt-out line | Adds "reply 'no' and I won't write again" to every email |
| Test address | Where test emails go |
| Log after campaign | Whether the bot sends you the log file after each campaign |

The main menu also has a **🌐 Dashboard** button (when Mirage runs on a host with a public address, it finds the link by itself) and **ℹ️ About**, which shows the version, where it's running, the sending account and the GitHub link. On its first start the bot sets its own description and, if it has no profile photo yet, the Mirage logo.

### Sign in with Google: one-time setup

Google only lets an app send from your Gmail if you create that app in Google Cloud. It's free and takes about 10 minutes, once.

1. Create a project at [console.cloud.google.com](https://console.cloud.google.com/projectcreate), for example `Mirage`.
2. Enable the [Gmail API](https://console.cloud.google.com/apis/library/gmail.googleapis.com).
3. Open [Google Auth Platform](https://console.cloud.google.com/auth/overview) → **Get started**. Name `Mirage`, your Gmail as support email, audience **External**.
4. **Audience → Test users** → add your Gmail.
5. **Clients → Create client → Desktop app** → **Download JSON**.
6. In the bot: **Accounts → Add → Sign in with Google**, send the JSON file, tap **Sign in**, choose your Gmail and tap **Allow**.
7. Your browser then shows "This site can't be reached". That's expected. Copy the whole address (it starts with `http://localhost`) and paste it into the bot.

Mirage asks only for permission to **send** email. It can't read your inbox. While the app is in Testing, Google signs you out after 7 days; tap **Publish app** under Audience to stop that.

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

`python app.py` signs you in (app password, Google sign-in, SMTP key or HTTPS API key), remembers you in your system's secure credential store, and walks you through the same steps as the bot, with a live progress screen. The **Telegram bot** menu item changes the token, shows the pairing code and the dashboard address, and restarts the bot.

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

## Web dashboard

Open your app's address (or http://localhost:8080 on your PC) and sign in. Everything the bot does, plus the settings that would otherwise need environment variables:

| Page | What you can do |
| --- | --- |
| Overview | Live campaign with Pause, Resume and Stop; sent today, this week and in total; bot status and safety nets |
| Campaign | Drop a file or paste contacts, untick people, choose or write the email, page through every email, send a test, send |
| Template | Edit subject and body, click to insert placeholders, live preview with your signature and opt-out line |
| Email accounts | Sign in with Google, add an app password or a Brevo / SendGrid key, switch, test, remove |
| Settings | Gap, max per campaign, daily limit, name, reply-to, signature, opt-out line, test address |
| Telegram | Bot status and token, restart, people allowed to use the bot (add by ID, remove), pairing code |
| Sent log | Search, download, import, and "forget" an address so it can be emailed again |
| Environment | Every setting with where its value comes from (host, saved in Mirage, default); edit public address, backup and Render service ID |
| Security & backup | Change password, sign out other devices, back up to Telegram, download or restore an encrypted backup |

**Render sync.** On Render, add a Render API key on the Environment page. Mirage then writes `ALLOWED_USER_IDS`, your bot token and your email sign-in into the service's environment variables, automatically whenever someone pairs or you sign in. Render applies them from the next deploy or restart.

The dashboard follows your system's light or dark mode, uses its own copy of the Inter font, and loads nothing from other sites.

## Use it responsibly

Email people you have a real reason to contact, keep the list small and personal, and stop when someone asks you to. Bulk unsolicited email breaks most providers' terms and anti-spam laws in many countries, and gets your account blocked.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `Login rejected` with Gmail | Use a 16-character [App Password](https://myaccount.google.com/apppasswords), not your normal password. 2-Step Verification must be on. |
| `Couldn't connect` / `Network is unreachable` on a server | The host blocks SMTP. Use **Sign in with Google** in the bot. |
| Google says "access blocked" or "app not verified" | Add your Gmail under Google Auth Platform → Audience → Test users. On the warning screen tap Continue: it's your own app |
| Google sign-in stops working after a week | Apps left in "Testing" are signed out after 7 days. Sign in again, or in Google Auth Platform → Audience tap **Publish app** |
| The bot doesn't reply | Check that Mirage is running, and that only one copy runs for this bot. On a free host it may be waking up: wait a minute. Every message the bot receives is written to `data/mirage.log` (or the server log). |
| "This bot is private" | You're not paired. Send `/start CODE` with the code from the log or dashboard, or set `ALLOWED_USER_IDS`. |
| Emails land in spam | Send fewer, more personal emails. Use your real name. With Brevo or SendGrid, verify your domain. |
| `File not found` on the command line | Put the file in the Mirage folder and use its exact name in quotes. |

## Project files

| File | What it does |
| --- | --- |
| `app.py` | Start here. Interactive app with the Telegram bot built in; `--server` for hosting |
| `bot.py` | Telegram bot screens and logic |
| `web.py` | Web server: sign-in, webhook, bot runner |
| `dashboard.py` | The dashboard's API |
| `render_sync.py` | Writes settings into Render's environment variables |
| `assets/app.js`, `assets/app.css` | The dashboard itself |
| `backup.py` | Encrypted backup to your Telegram chat, for hosts that wipe files |
| `deploy/mirage.service` | systemd service for always-on Linux machines (Manus, VPS) |
| `mirage.py` | Engine: reads files, finds emails, fills templates, sends. Also the command-line tool |
| `template.txt` | Your email template |
| `assets/` | Logo (SVG, PNG) and the bot's profile photo |
| `render.yaml`, `Dockerfile`, `Procfile` | Deployment settings for Render, Docker hosts and Procfile hosts |
| `HOSTING.md` | Hosting guide and a prompt for AI agents |
