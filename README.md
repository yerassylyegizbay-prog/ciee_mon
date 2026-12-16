# CIEE Connect → Telegram bot

Every 5 minutes the bot signs in to beacon.ciee.org and opens **Connect → Find a Host**. When a new host appears, it sends you a Telegram message with:

- the employer's name and location
- the jobs and hourly wages
- housing details, including the weekly cost and deposit
- how you get to work
- a link to the offer
- a second message containing the employer's full profile text

The bot runs for free on GitHub Actions, so it keeps working when your MacBook is off.

Setup takes about 15 minutes. Do the steps in order.

---

## 1. Create your Telegram bot (2 min)

1. In Telegram, open **@BotFather** and send `/newbot`.
2. Choose a name, for example *CIEE Watcher*, and a username that ends in `bot`, for example `yera_ciee_bot`.
3. BotFather sends you a **token** that looks like `8123456789:AAH...`. Keep it private, because anyone who has it can control your bot.
4. Open your new bot and press **Start**, or send it any message.

## 2. Find your chat ID (1 min)

Open this address in a browser, putting your token where it says `<TOKEN>`:

```
https://api.telegram.org/bot<TOKEN>/getUpdates
```

Look for `"chat":{"id":123456789`. That number is your **chat ID**. If the page shows `"result":[]`, send your bot another message and reload the page.

## 3. Put the code on GitHub (5 min)

1. Sign up at github.com if you don't have an account.
2. Go to **New repository**, name it e.g. `ciee-bot`, and set it to **Public**. A public repository gets free unlimited run time, and your passwords stay hidden because they go in Secrets (step 4), not in the code.
3. Click **uploading an existing file** and drag in `bot.py`, `requirements.txt`, `README.md` and `.gitignore`. Then click **Commit changes**.
4. Add the schedule file: click **Add file → Create new file** and type this exact name: `.github/workflows/monitor.yml`. Paste the contents of `monitor.yml` from the zip and click **Commit changes**.
   (On a Mac, the `.github` folder is hidden in Finder. Press **Cmd + Shift + .** to show it.)

## 4. Add your secrets (3 min)

In your repository, go to **Settings → Secrets and variables → Actions → New repository secret** and add these five secrets:

| Name | Value |
|---|---|
| `BEACON_USERNAME` | your CIEE Beacon user name |
| `BEACON_PASSWORD` | your CIEE Beacon password |
| `BEACON_PARTICIPANT_ID` | `390103` (the number in your Connect page's address) |
| `TELEGRAM_BOT_TOKEN` | the token from BotFather |
| `TELEGRAM_CHAT_ID` | your chat ID from step 2 |

## 5. Start it (1 min)

1. Open the **Actions** tab. If GitHub asks, click **I understand… enable them**.
2. Click **CIEE Connect monitor → Run workflow → Run workflow**.
3. Within about 2 minutes, Telegram should show **"✅ CIEE Connect bot is running"** and a list of the hosts that are currently on your page.

After that, the bot runs by itself around the clock. Each run lasts about 5.5 hours, and the hourly schedule starts the next run when the current one ends.

---

## Using it

- **/status**: shows when it last checked and how many hosts are on the page
- **/list**: shows every host the bot has seen so far
- Once a day it sends **"💤 Still watching"**. If that message stops arriving, the bot has stopped. Open the Actions tab to see what happened.
- If your password stops working, you get a **⚠️** message. After a failed login the bot waits 30 minutes before trying again, so it won't get your account locked. To fix it, update `BEACON_PASSWORD` in Secrets.

**To stop the bot:** go to Actions → CIEE Connect monitor → **⋯ → Disable workflow**.

## Notes

- The bot only reads what your **Find a Host** page shows, with the same filters that the site applies to your account. It doesn't apply to jobs or click anything except host profiles.
- GitHub sometimes starts scheduled runs a few minutes late, so a new offer might reach you a few minutes after it is posted.
- Automated access may not be allowed by CIEE's Terms & Conditions. Checking every 5 minutes is gentle, but the decision to run it is yours.
- If CIEE redesigns the site, the bot sends a ⚠️ message after 3 failed checks in a row. Send me the error and I can update it.

## Optional: run it on your Mac instead

```bash
cd ciee-bot
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
python -m playwright install chromium
cp .env.example .env      # then open .env and fill it in
python bot.py --once      # one test check
python bot.py             # keep watching (leave the Terminal window open)
```
