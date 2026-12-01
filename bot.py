#!/usr/bin/env python3
"""ASX_Bets Daily Top 10 Tickers bot.

Reads today's r/ASX_Bets daily discussion thread, counts ASX ticker mentions,
fetches closing prices, writes a Markdown report + SQLite history, notifies,
and optionally posts back to Reddit (only when POST_TO_REDDIT=true).

Usage:
    python bot.py [--dry-run] [--from-raw YYYY-MM-DD] [--login]
"""
import argparse
import csv
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
import traceback
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE / ".venv" / "lib"))
try:
    import tomllib
except ImportError:  # pragma: no cover
    import tomli as tomllib

DATA = BASE / "data"
RAW = DATA / "raw"
REPORTS = BASE / "reports"
LOGS = BASE / "logs"
MANUAL = BASE / "manual"
PROFILE = BASE / "browser_profile"
DB_PATH = DATA / "history.sqlite"
ASX_CSV = DATA / "asx_codes.csv"
LOG_PATH = LOGS / "bot.log"

ASX_CSV_URL = "https://www.asx.com.au/asx/research/ASXListedCompanies.csv"
KEYCHAIN_SERVICE = "asx_bets_bot"
SYDNEY = timezone(timedelta(hours=11))  # AEST (no DST in Dec); overridden below

TICKER_RE = re.compile(r"(?<![A-Za-z0-9$])(\$?)([A-Z0-9]{3})(?![A-Za-z0-9])")
MAX_CLICKS = 300


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #
def log(msg: str, level: str = "INFO") -> None:
    ts = datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z")
    line = f"{ts} [{level}] {msg}"
    print(line, flush=True)
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with open(LOG_PATH, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except OSError:
        pass


def notify(title: str, message: str) -> None:
    """macOS notification (best effort)."""
    safe_title = title.replace('"', "'")
    safe_msg = message.replace('"', "'").replace("\\", "")
    try:
        subprocess.run(
            ["osascript", "-e",
             f'display notification "{safe_msg}" with title "{safe_title}"'],
            check=False, timeout=15,
        )
    except Exception as exc:  # noqa: BLE001
        log(f"notification failed: {exc}", "WARN")


def notification_final(msg: str) -> None:
    """Send the user-facing one-liner on stdout + macOS notification."""
    log(f"NOTIFY: {msg}")
    notify("ASX_Bets Top 10", msg)


# --------------------------------------------------------------------------- #
# Config / time helpers
# --------------------------------------------------------------------------- #
def load_config() -> dict:
    with open(BASE / "config.toml", "rb") as fh:
        cfg = tomllib.load(fh)
    defaults = {
        "SUBREDDIT": "ASX_Bets",
        "THREAD_TITLE_KEYWORDS": ["daily"],
        "TOP_N": 10,
        "COUNT_ONCE_PER_COMMENT": True,
        "POST_TO_REDDIT": False,
        "MIN_DELAY_SECONDS": 2,
        "MAX_DELAY_SECONDS": 5,
    }
    for k, v in defaults.items():
        cfg.setdefault(k, v)
    return cfg


def sydney_now() -> datetime:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Australia/Sydney"))
    except Exception:  # noqa: BLE001
        return datetime.now(SYDNEY)


def today_str() -> str:
    return sydney_now().strftime("%Y-%m-%d")


def load_blacklist() -> set:
    path = BASE / "blacklist.txt"
    out = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            word = line.strip().upper()
            if word and not word.startswith("#"):
                out.add(word)
    return out


# --------------------------------------------------------------------------- #
# Step 2: ASX code list
# --------------------------------------------------------------------------- #
def refresh_asx_codes() -> set:
    import requests

    if ASX_CSV.exists():
        age = time.time() - ASX_CSV.stat().st_mtime
        if age < 7 * 86400:
            return parse_asx_codes(ASX_CSV)
    try:
        log(f"downloading ASX code list from {ASX_CSV_URL}")
        resp = requests.get(ASX_CSV_URL, timeout=45)
        resp.raise_for_status()
        tmp = ASX_CSV.with_suffix(".tmp")
        tmp.write_bytes(resp.content)
        codes = parse_asx_codes(tmp)
        if len(codes) < 500:
            raise ValueError(f"suspiciously small code list ({len(codes)})")
        tmp.replace(ASX_CSV)
        log(f"ASX code list refreshed: {len(codes)} codes")
        return codes
    except Exception as exc:  # noqa: BLE001
        log(f"ASX list download failed ({exc}); using cache", "WARN")
        if ASX_CSV.exists():
            return parse_asx_codes(ASX_CSV)
        raise


def parse_asx_codes(path: Path) -> set:
    codes = set()
    with open(path, encoding="utf-8-sig", errors="replace") as fh:
        lines = fh.read().splitlines()
    # Skip title row(s) until the real header containing "ASX code".
    header_idx = None
    for i, line in enumerate(lines):
        if "asx code" in line.lower():
            header_idx = i
            break
    if header_idx is None:
        return codes
    reader = csv.DictReader(lines[header_idx:])
    field = next((f for f in (reader.fieldnames or [])
                  if "code" in (f or "").lower()), None)
    if field is None:
        return codes
    for row in reader:
        val = (row.get(field) or "").strip().upper()
        if val:
            codes.add(val)
    return codes


# --------------------------------------------------------------------------- #
# Step 3A: PRAW (official API) if credentials in Keychain
# --------------------------------------------------------------------------- #
def keychain_get(account: str):
    try:
        res = subprocess.run(
            ["security", "find-generic-password", "-s", KEYCHAIN_SERVICE,
             "-a", account, "-w"],
            capture_output=True, text=True, timeout=15,
        )
        if res.returncode == 0:
            return res.stdout.strip()
    except Exception:  # noqa: BLE001
        pass
    return None


def try_praw(cfg: dict):
    cid = keychain_get("client_id")
    secret = keychain_get("client_secret")
    if not (cid and secret):
        return None
    try:
        import praw
        reddit = praw.Reddit(
            client_id=cid, client_secret=secret,
            user_agent="asx-bets-daily-bot/1.0 (personal, read-only)",
            check_for_async=False,
        )
        log("PRAW credentials found in Keychain")
        return reddit
    except Exception as exc:  # noqa: BLE001
        log(f"PRAW init failed: {exc}", "WARN")
        return None


def fetch_via_praw(reddit, cfg: dict) -> dict:
    sub = reddit.subreddit(cfg["SUBREDDIT"])
    post = find_thread_praw(sub, cfg)
    if post is None:
        raise RuntimeError("no matching daily thread found via PRAW")
    post.comments.replace_more(limit=None)
    comments = []
    for c in post.comments.list():
        body = getattr(c, "body", None)
        if body:
            comments.append({"id": c.id, "body": body})
    return {
        "date": today_str(),
        "source": "praw",
        "thread_title": post.title,
        "thread_url": f"https://www.reddit.com{post.permalink}",
        "thread_id": post.id,
        "thread_created_utc": datetime.fromtimestamp(
            post.created_utc, tz=timezone.utc).isoformat(),
        "reported_comment_count": post.num_comments,
        "comments": comments,
    }


def find_thread_praw(sub, cfg: dict):
    keys = [k.lower() for k in cfg["THREAD_TITLE_KEYWORDS"]]
    cutoff = datetime.now(timezone.utc) - timedelta(hours=20)
    for post in sub.hot(limit=30):
        title = post.title.lower()
        if all(k in title for k in keys):
            created = datetime.fromtimestamp(post.created_utc, tz=timezone.utc)
            if created >= cutoff:
                return post
    return None


# --------------------------------------------------------------------------- #
# Step 3B: Playwright with persistent profile
# --------------------------------------------------------------------------- #
def fetch_via_playwright(cfg: dict, headless: bool = True) -> dict:
    from playwright.sync_api import sync_playwright

    lo = float(cfg["MIN_DELAY_SECONDS"])
    hi = float(cfg["MAX_DELAY_SECONDS"])

    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE),
            headless=headless,
            viewport={"width": 1300, "height": 900},
        )
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            sub = cfg["SUBREDDIT"]
            url = f"https://old.reddit.com/r/{sub}/"
            log(f"opening {url}")
            page.goto(url, wait_until="domcontentloaded", timeout=60000)
            time.sleep(random.uniform(lo, hi))

            if "captcha" in page.url.lower() or page.locator("#captcha").count():
                raise RuntimeError("Reddit presented a CAPTCHA - stopping")

            keys = [k.lower() for k in cfg["THREAD_TITLE_KEYWORDS"]]
            candidate = None
            rows = page.locator("div.thing.link")
            for i in range(rows.count()):
                row = rows.nth(i)
                try:
                    title = row.locator("a.title").first.inner_text(timeout=3000)
                except Exception:  # noqa: BLE001
                    continue
                if not all(k in title.lower() for k in keys):
                    continue
                ts = row.locator("time").first.get_attribute("datetime", timeout=3000)
                created = None
                if ts:
                    created = datetime.fromisoformat(ts.replace("Z", "+00:00"))
                if created and created < datetime.now(timezone.utc) - timedelta(hours=20):
                    continue
                candidate = (row, title, created)
                break

            if candidate is None:
                raise RuntimeError("no daily thread found within last 20 hours")

            row, title, created = candidate
            link = row.locator("a.comments").first.get_attribute("href", timeout=3000)
            thread_url = link if link.startswith("http") else f"https://old.reddit.com{link}"
            log(f"thread: {title} ({created}) {thread_url}")
            page.goto(thread_url, wait_until="domcontentloaded", timeout=60000)
            time.sleep(random.uniform(lo, hi))
            if "captcha" in page.url.lower() or page.locator("#captcha").count():
                raise RuntimeError("Reddit presented a CAPTCHA - stopping")

            clicks = 0
            while clicks < MAX_CLICKS:
                more = page.locator("span.morecomments a, a.morecomments, "
                                    "div.commentarea span.morecomments a")
                link_el = None
                for i in range(more.count()):
                    el = more.nth(i)
                    try:
                        if el.is_visible():
                            link_el = el
                            break
                    except Exception:  # noqa: BLE001
                        continue
                if link_el is None:
                    break
                try:
                    link_el.click()
                except Exception as exc:  # noqa: BLE001
                    log(f"load-more click failed: {exc}", "WARN")
                    break
                clicks += 1
                time.sleep(random.uniform(lo, hi))
                if clicks % 20 == 0:
                    log(f"loaded more comments: {clicks} clicks")

            log(f"finished loading comments ({clicks} clicks)")

            bodies = page.locator("div.commentarea div.comment div.usertext-body div.md")
            comments = []
            for i in range(bodies.count()):
                try:
                    cid = bodies.nth(i).evaluate(
                        "(el) => { const c = el.closest('.comment');"
                        " return c ? c.getAttribute('data-fullname') : null; }")
                    text = bodies.nth(i).inner_text()
                except Exception:  # noqa: BLE001
                    continue
                if text and text.strip():
                    comments.append({"id": cid or f"idx{i}", "body": text})

            reported = None
            try:
                stat = page.locator("div.commentarea div.panestack-title span.title"
                                    ", .commentarea .panestack-title .title").first
                m = re.search(r"(\d+)", stat.inner_text(timeout=3000))
                if m:
                    reported = int(m.group(1))
            except Exception:  # noqa: BLE001
                pass

            return {
                "date": today_str(),
                "source": "playwright",
                "thread_title": title,
                "thread_url": thread_url,
                "thread_created_utc": created.isoformat() if created else None,
                "reported_comment_count": reported,
                "clicks": clicks,
                "comments": comments,
            }
        finally:
            ctx.close()


def do_login() -> None:
    """First-time manual login helper (visible browser)."""
    from playwright.sync_api import sync_playwright
    log("opening visible browser for manual login")
    with sync_playwright() as pw:
        ctx = pw.chromium.launch_persistent_context(
            user_data_dir=str(PROFILE), headless=False,
            viewport={"width": 1300, "height": 900})
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://old.reddit.com/login", wait_until="domcontentloaded")
        print("Log in by hand in the window. Press Enter here when finished.")
        try:
            input()
        except EOFError:
            time.sleep(120)
        ctx.close()
    log("login session saved to browser_profile")


# --------------------------------------------------------------------------- #
# Step 3C: manual fallback
# --------------------------------------------------------------------------- #
def manual_status() -> str:
    """Return 'ok', 'missing' or 'stale' for manual/thread.txt."""
    path = MANUAL / "thread.txt"
    if not path.exists():
        return "missing"
    mtime = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
    if mtime.date() != sydney_now().date():
        return "stale"
    return "ok"


def fetch_manual() -> dict:
    path = MANUAL / "thread.txt"
    status = manual_status()
    if status == "missing":
        raise RuntimeError("manual/thread.txt not found - paste today's thread")
    if status == "stale":
        raise RuntimeError(
            "manual/thread.txt is not from today - paste today's thread")
    text = path.read_text(encoding="utf-8")
    blocks = [b.strip() for b in re.split(r"\n\s*\n", text) if b.strip()]
    log(f"manual fallback used: {len(blocks)} blocks from {path}")
    return {
        "date": today_str(),
        "source": "manual",
        "thread_title": "manual input",
        "thread_url": None,
        "thread_created_utc": None,
        "reported_comment_count": None,
        "comments": [{"id": f"m{i}", "body": b} for i, b in enumerate(blocks)],
    }


# --------------------------------------------------------------------------- #
# Step 4: counting
# --------------------------------------------------------------------------- #
def count_tickers(comments, asx_codes: set, blacklist: set,
                  once_per_comment: bool = True):
    counts = {}
    comment_sets = {}
    for c in comments:
        body = c.get("body", "")
        seen = set()
        for m in TICKER_RE.finditer(body):
            has_dollar, code = m.group(1), m.group(2)
            if code not in asx_codes:
                continue
            if not has_dollar and code in blacklist:
                continue
            seen.add(code)
        for code in seen:
            counts[code] = counts.get(code, 0) + 1
            comment_sets[code] = comment_sets.get(code, 0) + 1
    return counts, comment_sets


def raw_candidate_list(comments):
    """All uppercase 3-char candidates regardless of validity (for review)."""
    counts = {}
    for c in comments:
        for m in TICKER_RE.finditer(c.get("body", "")):
            code = m.group(2)
            counts[code] = counts.get(code, 0) + 1
    return sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))


# --------------------------------------------------------------------------- #
# Step 5: prices
# --------------------------------------------------------------------------- #
def fetch_prices(codes, retries=3, wait=15 * 60):
    import yfinance as yf

    out = {}
    today = sydney_now().date()
    for code in codes:
        symbol = f"{code}.AX"
        data = None
        for attempt in range(retries):
            try:
                hist = yf.Ticker(symbol).history(period="10d", interval="1d",
                                                 auto_adjust=False)
                if hist is not None and not hist.empty:
                    idx = hist.index[-1]
                    last_day = idx.date() if hasattr(idx, "date") else idx
                    if last_day == today or attempt == retries - 1:
                        data = hist
                        break
                    log(f"{code}: latest bar {last_day} != today {today}; "
                        f"retry {attempt + 1}/{retries}")
                    time.sleep(wait)
                else:
                    data = None
                    break
            except Exception as exc:  # noqa: BLE001
                log(f"{code}: price fetch error {exc}", "WARN")
                time.sleep(5)
        if data is None or data.empty:
            out[code] = {"close": None, "pct": None, "date": None, "stale": True}
            continue
        try:
            closes = data["Close"].dropna()
            close = float(closes.iloc[-1])
            prev = float(closes.iloc[-2]) if len(closes) > 1 else None
            pct = ((close - prev) / prev * 100) if prev else None
            idx = closes.index[-1]
            bar_day = idx.date() if hasattr(idx, "date") else idx
            out[code] = {
                "close": close,
                "pct": pct,
                "date": str(bar_day),
                "stale": bar_day != today,
            }
        except Exception as exc:  # noqa: BLE001
            log(f"{code}: price parse error {exc}", "WARN")
            out[code] = {"close": None, "pct": None, "date": None, "stale": True}
    return out


# --------------------------------------------------------------------------- #
# Step 6: DB + report
# --------------------------------------------------------------------------- #
def init_db():
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.execute("""CREATE TABLE IF NOT EXISTS history (
        date TEXT NOT NULL, ticker TEXT NOT NULL, mentions INTEGER,
        comment_count INTEGER, close REAL, pct_change REAL, rank INTEGER,
        PRIMARY KEY (date, ticker))""")
    con.execute("""CREATE TABLE IF NOT EXISTS posts (
        date TEXT PRIMARY KEY, posted_at TEXT, reddit_id TEXT)""")
    con.commit()
    return con


def prev_ranks(con, date_str: str) -> dict:
    cur = con.execute(
        "SELECT date FROM history WHERE date < ? ORDER BY date DESC LIMIT 1",
        (date_str,))
    row = cur.fetchone()
    if not row:
        return {}
    return {t: r for t, r in con.execute(
        "SELECT ticker, rank FROM history WHERE date = ?", (row[0],))}


def save_history(con, date_str, rows):
    con.execute("DELETE FROM history WHERE date = ?", (date_str,))
    con.executemany(
        "INSERT INTO history (date, ticker, mentions, comment_count, close, "
        "pct_change, rank) VALUES (?,?,?,?,?,?,?)", rows)
    con.commit()


def fmt_price(v):
    return f"${v:.3f}" if v is not None else "n/a"


def build_report(date_str, top_rows, prev, total_comments, stale_note) -> str:
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    nice = dt.strftime("%a %d %b %Y")
    lines = [f"**Top {len(top_rows)} most mentioned tickers - {nice}**", "",
             "| # | Ticker | Mentions | Close | Day % | vs yesterday |",
             "|---|---|---|---|---|---|"]
    for rank, ticker, mentions, close, pct in top_rows:
        if pct is None:
            pct_s = "n/a"
        elif pct < 0:
            pct_s = f"🔴 {pct:+.2f}%"
        else:
            pct_s = f"🟢 {pct:+.2f}%"
        if ticker in prev:
            delta = prev[ticker] - rank
            if delta > 0:
                vs = f"⬆️ {delta}"
            elif delta < 0:
                vs = f"⬇️ {abs(delta)}"
            else:
                vs = "—"
        else:
            vs = "NEW"
        lines.append(f"| {rank} | ${ticker} | {mentions} | {fmt_price(close)} "
                     f"| {pct_s} | {vs} |")
    lines.append("")
    if stale_note:
        lines.append(stale_note)
        lines.append("")
    lines.append("^(I'm a bot. Mentions counted from today's daily thread. "
                 "Not financial advice.)")
    return "\n".join(lines) + "\n"


def write_report(date_str, text):
    REPORTS.mkdir(parents=True, exist_ok=True)
    path = REPORTS / f"{date_str}.md"
    path.write_text(text, encoding="utf-8")
    log(f"report written: {path}")
    return path


def write_post_file(date_str: str, table_md: str) -> Path:
    """Ready-to-paste profile post: title + body."""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    nice = dt.strftime("%a %d %b %Y")
    title = f"ASX_Bets Top 10 Tickers - {nice}"
    body = (table_md.rstrip()
            + "\n\nSources: r/ASX_Bets daily discussion thread; "
              "closing prices via Yahoo Finance.\n")
    content = f"TITLE:\n{title}\n\nBODY:\n{body}"
    path = REPORTS / f"{date_str}_post.md"
    path.write_text(content, encoding="utf-8")
    log(f"post draft written: {path}")
    pbcopy(content)
    return path


def pbcopy(text):
    try:
        subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False,
                       timeout=10)
    except Exception as exc:  # noqa: BLE001
        log(f"pbcopy failed: {exc}", "WARN")


# --------------------------------------------------------------------------- #
# Step 7: posting
# --------------------------------------------------------------------------- #
def already_posted(con, date_str) -> bool:
    return con.execute("SELECT 1 FROM posts WHERE date = ?",
                       (date_str,)).fetchone() is not None


def post_to_reddit(reddit, thread_id, text, date_str, con):
    if already_posted(con, date_str):
        log("already posted today - skipping")
        return False
    submission = reddit.submission(id=thread_id)
    comment = submission.reply(text)
    con.execute("INSERT INTO posts (date, posted_at, reddit_id) VALUES (?,?,?)",
                (date_str, datetime.now(timezone.utc).isoformat(), comment.id))
    con.commit()
    log(f"posted to Reddit: {comment.id}")
    return True


# --------------------------------------------------------------------------- #
# Main pipeline
# --------------------------------------------------------------------------- #
def raw_path(date_str: str) -> Path:
    return RAW / f"{date_str}.json"


def get_thread_data(cfg: dict, manual_only: bool = False):
    """Returns (thread dict, praw_client or None)."""
    if manual_only:
        data = fetch_manual()
        notification_final("Manual refresh mode: used manual/thread.txt.")
        return data, None
    reddit = try_praw(cfg)
    if reddit is not None:
        try:
            return fetch_via_praw(reddit, cfg), reddit
        except Exception as exc:  # noqa: BLE001
            log(f"PRAW fetch failed: {exc}", "WARN")
    try:
        profile_has_state = any(PROFILE.iterdir()) if PROFILE.exists() else False
        if not profile_has_state:
            log("no browser session yet; trying headless anyway", "WARN")
        return fetch_via_playwright(cfg, headless=True), None
    except Exception as exc:  # noqa: BLE001
        log(f"Playwright fetch failed: {exc}", "WARN")
    data = fetch_manual()
    notification_final("Manual input used - Reddit and API both failed.")
    return data, None


def run(dry_run=False, from_raw=None, login=False, manual_only=False):
    cfg = load_config()
    date_str = from_raw or today_str()
    log(f"=== run date={date_str} dry_run={dry_run} from_raw={from_raw} ===")

    if login:
        do_login()
        return

    asx_codes = refresh_asx_codes()
    blacklist = load_blacklist()
    log(f"blacklist entries: {len(blacklist)}; asx codes: {len(asx_codes)}")

    reddit = None
    if from_raw:
        path = raw_path(date_str)
        if not path.exists():
            raise RuntimeError(f"raw file not found: {path}")
        thread = json.loads(path.read_text(encoding="utf-8"))
        log(f"re-processing saved raw comments from {path}")
    else:
        thread, reddit = get_thread_data(cfg, manual_only=manual_only)
        RAW.mkdir(parents=True, exist_ok=True)
        raw_path(date_str).write_text(json.dumps(thread, indent=2),
                                      encoding="utf-8")
        log(f"raw comments saved: {len(thread.get('comments', []))}")

    comments = thread.get("comments", [])
    log(f"comments collected: {len(comments)}"
        f" (post reports {thread.get('reported_comment_count')})")

    counts, comment_sets = count_tickers(
        comments, asx_codes, blacklist, cfg["COUNT_ONCE_PER_COMMENT"])
    if not counts:
        notification_final(f"No ASX ticker mentions found for {date_str}.")
        return

    ranking = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
    top = ranking[: int(cfg["TOP_N"])]
    log(f"top {len(top)}: " + ", ".join(f"{t}:{n}" for t, n in top))

    prices = fetch_prices([t for t, _ in top])
    missing_today = sum(1 for p in prices.values() if p["stale"])
    if missing_today > len(prices) / 2:
        con = init_db()
        save_history(con, date_str,
                     [(date_str, t, n, comment_sets.get(t, 0), None, None, i + 1)
                      for i, (t, n) in enumerate(ranking)])
        con.close()
        notification_final(f"No fresh prices for {missing_today}/{len(prices)} "
                           f"tickers - likely ASX holiday. No report.")
        log("treated as ASX holiday; no report produced", "WARN")
        return

    stale_note = ""
    if missing_today:
        stale_note = (f"^(Price note: {missing_today} ticker(s) had no bar dated "
                      "today (possible data delay).)")

    con = init_db()
    prev = prev_ranks(con, date_str)
    rows_for_db = []
    top_rows = []
    for i, (ticker, mentions) in enumerate(ranking, start=1):
        p = prices.get(ticker, {"close": None, "pct": None})
        rows_for_db.append((date_str, ticker, mentions,
                            comment_sets.get(ticker, 0), p["close"], p["pct"], i))
        if i <= len(top):
            top_rows.append((i, ticker, mentions, p["close"], p["pct"]))
    save_history(con, date_str, rows_for_db)

    report = build_report(date_str, top_rows, prev, len(comments), stale_note)
    path = write_report(date_str, report)

    if dry_run:
        log("dry-run: printing report only")
        print(report)
        top3 = ", ".join(f"${t}" for _, t, *_ in top_rows[:3])
        notification_final(f"DRY RUN {date_str}: {top3} "
                           f"({len(comments)} comments)")
        con.close()
        return {"report": path, "ranking": ranking, "raw_candidates":
                raw_candidate_list(comments), "thread": thread}

    post_path = write_post_file(date_str, report)
    log(f"clipboard: post draft for {date_str} ({post_path.name})")
    top3 = ", ".join(f"${t} ({n})" for _, t, n, *_ in top_rows[:3])
    notification_final(f"{date_str}: {top3}. {len(comments)} comments "
                       f"analysed.")

    if cfg["POST_TO_REDDIT"] and reddit is not None:
        try:
            if thread.get("thread_id"):
                post_to_reddit(reddit, thread["thread_id"], report, date_str, con)
        except Exception as exc:  # noqa: BLE001
            log(f"posting failed: {exc}", "ERROR")
            notification_final(f"Posting failed: {exc}")
    else:
        log("POST_TO_REDDIT is false or API unavailable - not posting")
    con.close()


def main():
    ap = argparse.ArgumentParser(description="ASX_Bets daily top tickers bot")
    ap.add_argument("--dry-run", action="store_true",
                    help="no posting, print only")
    ap.add_argument("--from-raw", metavar="YYYY-MM-DD",
                    help="re-process saved raw comments")
    ap.add_argument("--manual-only", action="store_true",
                    help="skip Reddit/API, read manual/thread.txt only")
    ap.add_argument("--login", action="store_true",
                    help="open a visible browser for first-time Reddit login")
    args = ap.parse_args()
    try:
        result = run(dry_run=args.dry_run, from_raw=args.from_raw,
                     login=args.login, manual_only=args.manual_only)
    except Exception as exc:  # noqa: BLE001
        log(f"FATAL: {exc}", "ERROR")
        log(traceback.format_exc(), "ERROR")
        notification_final(f"Failed: {exc}")
        sys.exit(1)
    if args.dry_run and result:
        print("\n--- TOP 20 RAW CANDIDATES ---")
        bl = load_blacklist()
        for code, n in result["raw_candidates"][:20]:
            flag = "BLACKLISTED" if code in bl else ""
            print(f"{code}\t{n}\t{flag}")
        print("\n--- THREAD ---")
        print(f"title: {result['thread'].get('thread_title')}")
        print(f"comments: {len(result['thread'].get('comments', []))}")
        print(f"reported: {result['thread'].get('reported_comment_count')}")


if __name__ == "__main__":
    main()
