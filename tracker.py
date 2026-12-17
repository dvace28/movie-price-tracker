"""
Movie ticket price tracker (prototype) - one movie, one venue.

Opens BookMyShow's seat-layout page in a real Edge window (like a normal visitor),
captures the JSON the page itself loads (seatlayout/v1/primary), and saves a
timestamped snapshot of every show's seat-class prices + availability to SQLite.

Usage:
    .venv\\Scripts\\python tracker.py            # one capture run
    .venv\\Scripts\\python tracker.py --parse-har <file.har>   # offline test, no browser
"""
import argparse
import json
import random
import re
import sqlite3
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
DB_PATH = HERE / "prices.db"
RAW_DIR = HERE / "raw"
PROFILE_DIR = HERE / "browser_profile"
IST = timezone(timedelta(hours=5, minutes=30))
PRICE_API = "seatlayout/v1/primary"
HOME = "https://in.bookmyshow.com/"


# ---------------------------------------------------------------- database
SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    status TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS snapshots (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id INTEGER NOT NULL REFERENCES runs(id),
    captured_at TEXT NOT NULL,          -- IST ISO time of capture
    event_code TEXT, event_name TEXT,
    venue_code TEXT, venue_name TEXT,
    session_id TEXT,
    show_date TEXT,                     -- YYYY-MM-DD
    show_time TEXT,                     -- e.g. 07:45 PM
    show_datetime TEXT,                 -- IST ISO
    minutes_to_show INTEGER,
    show_avail_status TEXT,
    category_code TEXT, category_name TEXT, price_code TEXT,
    price REAL,
    avail_status TEXT                   -- 3/2/1, appears to be available/filling/almost full
);
CREATE INDEX IF NOT EXISTS ix_snap_show ON snapshots(session_id, category_code, captured_at);
"""


def db_connect():
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    return con


# ---------------------------------------------------------------- parsing
def parse_show_dt(s):
    """'202611201945' -> aware IST datetime."""
    return datetime.strptime(s, "%Y%m%d%H%M").replace(tzinfo=IST)


def parse_payload(payload, captured_at):
    """Turn one seatlayout/v1/primary JSON into flat snapshot rows."""
    d = payload["data"]
    ev, venue = d.get("eventData", {}), d.get("venue", {})
    rows = []
    for show in d.get("showTimes", []):
        show_dt = parse_show_dt(show["showDateTime"])
        mins = int((show_dt - captured_at).total_seconds() // 60)
        for cat in show.get("categories", []):
            rows.append({
                "captured_at": captured_at.isoformat(timespec="seconds"),
                "event_code": ev.get("eventCode"), "event_name": ev.get("eventName"),
                "venue_code": venue.get("venueCode"), "venue_name": venue.get("venueName"),
                "session_id": show.get("sessionId"),
                "show_date": show_dt.strftime("%Y-%m-%d"),
                "show_time": show.get("showTime"),
                "show_datetime": show_dt.isoformat(timespec="minutes"),
                "minutes_to_show": mins,
                "show_avail_status": show.get("availStatus"),
                "category_code": cat.get("areaCatCode"),
                "category_name": cat.get("priceDesc"),
                "price_code": cat.get("priceCode"),
                "price": float(cat["curPrice"]) if cat.get("curPrice") else None,
                "avail_status": cat.get("availStatus"),
            })
    return rows


def save_rows(con, run_id, rows):
    cols = list(rows[0].keys()) if rows else []
    for r in rows:
        con.execute(
            f"INSERT INTO snapshots (run_id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})",
            [run_id, *[r[c] for c in cols]],
        )
    con.commit()


def save_raw(payload, tag):
    RAW_DIR.mkdir(exist_ok=True)
    path = RAW_DIR / f"{datetime.now(IST):%Y%m%d_%H%M%S}_{tag}.json"
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    return path


# ---------------------------------------------------------------- browser
def human_pause(cfg, factor=1.0):
    time.sleep(random.uniform(cfg["min_wait_seconds"], cfg["max_wait_seconds"]) * factor)


def human_browse(page):
    """A little natural movement/scrolling on the page."""
    try:
        for _ in range(random.randint(2, 4)):
            page.mouse.move(random.randint(200, 1000), random.randint(150, 650), steps=random.randint(8, 20))
            page.mouse.wheel(0, random.randint(150, 450))
            time.sleep(random.uniform(0.6, 1.8))
    except Exception:
        pass


def discover_seat_layout_urls(page, cfg):
    """Optional: open a listing page and pick up seat-layout links for our event+venue."""
    url = cfg.get("discovery_url")
    if not url:
        return []
    pattern = re.compile(
        rf"seat-layout/{cfg['event_code']}/{cfg['venue_code']}/(\d+)/(\d{{8}})"
    )
    found_text = []
    page.on("response", lambda r: found_text.append(r) if "bookmyshow.com" in r.url else None)
    page.goto(url, wait_until="domcontentloaded")
    human_pause(cfg, 0.6)
    human_browse(page)
    texts = [page.content()]
    for r in found_text:
        try:
            if "json" in (r.headers.get("content-type") or ""):
                texts.append(r.text())
        except Exception:
            pass
    one_per_date = {}
    for t in texts:
        for session, date in pattern.findall(t):
            one_per_date.setdefault(date, session)
    return [
        f"https://in.bookmyshow.com/movies/{cfg['region_code']}/seat-layout/"
        f"{cfg['event_code']}/{cfg['venue_code']}/{s}/{d}"
        for d, s in sorted(one_per_date.items())
    ]


def capture(cfg):
    from playwright.sync_api import sync_playwright, TimeoutError as PWTimeout

    con = db_connect()
    started = datetime.now(IST)
    run_id = con.execute(
        "INSERT INTO runs (started_at, status) VALUES (?, 'running')", (started.isoformat(timespec="seconds"),)
    ).lastrowid
    con.commit()

    total_rows, notes, status = 0, [], "ok"
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR),
            channel=cfg.get("browser_channel", "msedge"),
            headless=cfg.get("headless", False),
            viewport={"width": 1366, "height": 768},
            locale="en-IN",
            timezone_id="Asia/Kolkata",
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            # Start like a normal visitor: home page first.
            page.goto(HOME, wait_until="domcontentloaded")
            human_pause(cfg)
            human_browse(page)

            urls = discover_seat_layout_urls(page, cfg) or []
            today = datetime.now(IST).strftime("%Y%m%d")
            for u in cfg.get("seat_layout_urls", []):
                if u not in urls and u.rstrip("/").split("/")[-1] >= today:
                    urls.append(u)
            if not urls:
                status, notes = "no_urls", ["no seat-layout URL for today or later; update config.json"]

            seen_dates = set()
            for url in urls:
                date = url.rstrip("/").split("/")[-1]
                if date in seen_dates:          # one page per date gives every show of that date
                    continue
                human_pause(cfg)
                try:
                    with page.expect_response(
                        lambda r: PRICE_API in r.url and r.request.method == "GET", timeout=45_000
                    ) as resp_info:
                        page.goto(url, wait_until="domcontentloaded")
                    resp = resp_info.value
                    if resp.status != 200:
                        notes.append(f"{date}: HTTP {resp.status}")
                        status = "partial"
                        continue
                    payload = resp.json()
                except PWTimeout:
                    notes.append(f"{date}: price API not seen (page changed, blocked, or show over)")
                    status = "partial"
                    continue
                save_raw(payload, f"seatlayout_{date}")
                rows = parse_payload(payload, datetime.now(IST))
                save_rows(con, run_id, rows)
                total_rows += len(rows)
                seen_dates.add(date)
                shows = sorted({(r["show_date"], r["show_time"]) for r in rows})
                print(f"  {date}: {len(shows)} shows, {len(rows)} price rows")
                human_browse(page)
        except Exception as e:
            status, notes = "error", notes + [repr(e)]
        finally:
            human_pause(cfg, 0.3)
            ctx.close()

    if total_rows == 0 and status == "ok":
        status = "empty"
    con.execute(
        "UPDATE runs SET finished_at=?, status=?, note=? WHERE id=?",
        (datetime.now(IST).isoformat(timespec="seconds"), status, "; ".join(notes), run_id),
    )
    con.commit()
    print(f"Run {run_id}: {status}, {total_rows} rows saved. {'; '.join(notes)}")
    return 0 if status in ("ok", "partial") else 1


def parse_har(har_path):
    """Offline check: parse the price call out of a HAR file and store it as a run."""
    har = json.loads(Path(har_path).read_text(encoding="utf-8"))
    con = db_connect()
    for e in har["log"]["entries"]:
        if PRICE_API in e["request"]["url"] and e["response"]["status"] == 200:
            captured = datetime.fromisoformat(e["startedDateTime"].replace("Z", "+00:00")).astimezone(IST)
            payload = json.loads(e["response"]["content"]["text"])
            rows = parse_payload(payload, captured)
            if rows and con.execute(
                "SELECT 1 FROM snapshots WHERE ABS(julianday(captured_at) - julianday(?)) * 86400 < 10 "
                "AND venue_code=? AND session_id=? LIMIT 1",
                (rows[0]["captured_at"], rows[0]["venue_code"], rows[0]["session_id"]),
            ).fetchone():
                print(f"skip (already imported): {captured:%Y-%m-%d %H:%M} show date {rows[0]['show_date']}")
                continue
            run_id = con.execute(
                "INSERT INTO runs (started_at, finished_at, status, note) VALUES (?, ?, 'ok', 'from HAR')",
                (captured.isoformat(timespec="seconds"),) * 2,
            ).lastrowid
            save_rows(con, run_id, rows)
            print(f"HAR run {run_id}: {len(rows)} rows, captured {captured:%Y-%m-%d %H:%M}, show date {rows[0]['show_date'] if rows else '-'}")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--parse-har", help="import the price call from a HAR file instead of browsing")
    args = ap.parse_args()
    if args.parse_har:
        parse_har(args.parse_har)
        sys.exit(0)
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    sys.exit(capture(cfg))
