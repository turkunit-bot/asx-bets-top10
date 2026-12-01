# ASX_Bets Top 10

A small personal bot that reads the r/ASX_Bets daily discussion thread once per ASX trading day, counts which listed ASX ticker codes the community mentions most, adds each top ticker's closing price and daily percentage move, and produces a Markdown leaderboard.

**What it does each weekday after the close**

1. Loads today's daily discussion thread (25 comments feed, keyword-matched, max 20 hours old).
2. Reads every comment body.
3. Counts 3-character uppercase ticker codes, validated against the official ASX listed-companies list. Codes written with a `$` prefix always count; bare codes are ignored if they appear in `blacklist.txt` (common English words and market slang that collide with real tickers).
4. Ranks tickers by mention count, takes the top 10, and fetches about a week of daily closes for each (`{CODE}.AX`).
5. Writes `reports/YYYY-MM-DD.md`, stores the full ranking in `data/history.sqlite`, sends a macOS notification with the top 3, copies the table to the clipboard, and produces a ready-to-paste profile post draft.

**Access rules the bot follows**

* One thread, read once per day — never repeated polling.
* No proxies, rotating IPs, stealth/anti-detection plugins, CAPTCHA solvers or spoofed user agents.
* No Reddit `.json` endpoints.
* On a block or CAPTCHA it stops and reports rather than retrying around it.
* Posting, commenting and voting stay disabled unless `POST_TO_REDDIT = true`, which requires explicit subreddit-mod approval and API credentials.
* No passwords in the code. Credentials live in the macOS Keychain under the service `asx_bets_bot`.

**Input modes, in priority order**

| Mode | When | Notes |
|---|---|---|
| PRAW | `client_id` and `client_secret` found in Keychain | Official API, preferred |
| Manual paste | `manual/thread.txt` written today | Used while API access is pending |
| Playwright | Browser session saved in `browser_profile/` | Kept for reference; currently blocked by Reddit |

**Usage**

```bash
python bot.py                 # normal daily run
python bot.py --dry-run       # no posting, print the table and top-20 candidates
python bot.py --from-raw 2026-12-01   # re-process saved comments, no Reddit visit
python bot.py --manual-only   # read manual/thread.txt only
python bot.py --login         # first-time interactive browser login
```

**Scheduling**

`~/Library/LaunchAgents/com.user.asxbetsbot.plist` runs the bot Monday to Friday at 16:30 Australia/Sydney and logs to `logs/`. launchd runs a missed job when the Mac wakes.

**Layout**

```
bot.py           main script
config.toml      settings (subreddit, keywords, top N, posting switch, delays)
blacklist.txt    words that must never count as tickers
data/            ASX code cache, raw thread snapshots, SQLite history
reports/         daily Markdown reports and profile-post drafts
manual/          hand-pasted thread text
logs/            bot.log and launchd output
```

**Disclaimer**

I'm a bot. Mentions are counted from the daily thread. Nothing here is financial advice.
