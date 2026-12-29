"""
District (district.in) source for the price tracker.

District's cinema page loads /gw/consumer/movies/v1/cinema/sessions?cinemaId=..&date=..
which returns every show at the cinema for that date: per seat class price AND exact
seats available / total (BookMyShow only gives a 3/2/1 status).

Usage:
    .venv\\Scripts\\python district.py --parse-har <file.har>   # import a District HAR
    .venv\\Scripts\\python district.py                          # capture via Playwright (Edge)
"""
import argparse
import json
import os
import re
import sys
from datetime import datetime, timedelta
from pathlib import Path

from tracker import HERE, IST, PROFILE_DIR, db_connect, parse_show_dt, save_raw

API = "gw/consumer/movies/v1/cinema/sessions"
API_URL = ("https://www.district.in/gw/consumer/movies/v1/cinema/sessions?meta=1&reqData=1&version=3"
           "&site_id=1&channel=web&child_site_id=1&platform=district&cinemaId={cid}&date={date}")
STATUS = {"G": "3", "Y": "2", "O": "2", "R": "1"}   # green / yellow-orange / red -> same scale as BMS


def ensure_columns(con):
    have = {r[1] for r in con.execute("PRAGMA table_info(snapshots)")}
    for col, typ in (("source", "TEXT"), ("seats_avail", "INTEGER"), ("seats_total", "INTEGER")):
        if col not in have:
            con.execute(f"ALTER TABLE snapshots ADD COLUMN {col} {typ}")
    con.commit()


def load_cfg():
    cfg = json.loads((HERE / "config.json").read_text(encoding="utf-8"))
    return cfg, cfg.get("district", {})


PROXY_VARS = ("PROXY_SERVER", "PROXY_USER", "PROXY_PASS")


def proxy_settings():
    """Playwright proxy dict on GitHub Actions; None for local runs.

    Uses district.proxy in config.json when set, otherwise the repo secrets.
    """
    if os.environ.get("GITHUB_ACTIONS") != "true":
        return None
    p = load_cfg()[1].get("proxy") or {}
    if p.get("server"):
        return {"server": p["server"], "username": p.get("username", ""), "password": p.get("password", "")}
    vals = {v: os.environ.get(v, "").strip() for v in PROXY_VARS}
    missing = [v for v in PROXY_VARS if not vals[v]]
    if missing:
        sys.exit(f"Missing GitHub secret(s): {', '.join(missing)}")      # names only, never values
    return {"server": vals["PROXY_SERVER"], "username": vals["PROXY_USER"], "password": vals["PROXY_PASS"]}


def redact(text, proxy):
    """Remove proxy values from error text (browser launch errors include the command line)."""
    server = proxy["server"]
    for secret in (server, server.split("://")[-1], proxy["username"], proxy["password"]):
        text = text.replace(secret, "***")
    return text


def parse_payload(d, captured_at, dcfg):
    """One cinema/sessions JSON -> flat snapshot rows (same table as BookMyShow, source='district')."""
    cin = d["meta"]["cinema"]
    venue_code = dcfg.get("venue_codes", {}).get(str(cin["id"]), f"D{cin['id']}")
    movies = {m["id"]: m for m in d["meta"].get("movies", [])}
    wanted = [w.lower() for w in dcfg.get("track_movies", [])]
    rows = []
    for s in d.get("pageData", {}).get("sessions", []):
        m = movies.get(s["mid"], {})
        name = m.get("name", s["mid"])
        if wanted and not any(w in name.lower() for w in wanted):
            continue
        show_dt = datetime.fromisoformat(s["showTimeISO"])
        for a in s.get("areas", []):
            rows.append({
                "captured_at": captured_at.isoformat(timespec="seconds"),
                "event_code": s["mid"], "event_name": f"{name} ({s.get('scrnFmt') or m.get('scrnFmt', '')})",
                "venue_code": venue_code, "venue_name": cin.get("name"),
                "session_id": s["sid"],
                "show_date": s["showDate"], "show_time": s["showTimeText"],
                "show_datetime": show_dt.isoformat(timespec="minutes"),
                "minutes_to_show": int((show_dt - captured_at).total_seconds() // 60),
                "show_avail_status": STATUS.get(s.get("statusColor"), s.get("statusColor")),
                "category_code": a.get("code"), "category_name": a.get("label"), "price_code": a.get("typeCode"),
                "price": float(a["price"]) if a.get("price") is not None else None,
                "avail_status": STATUS.get(a.get("statusColor"), a.get("statusColor")),
                "source": "district",
                "seats_avail": a.get("sAvail"), "seats_total": a.get("sTotal"),
            })
    return rows


def store(con, rows, note):
    """Insert one capture as a run, skipping it if already imported (same venue+session within 10 s)."""
    if not rows:
        return 0
    if con.execute(
        "SELECT 1 FROM snapshots WHERE ABS(julianday(captured_at) - julianday(?)) * 86400 < 10 "
        "AND venue_code=? AND session_id=? AND source='district' LIMIT 1",
        (rows[0]["captured_at"], rows[0]["venue_code"], rows[0]["session_id"]),
    ).fetchone():
        return 0
    run_id = con.execute(
        "INSERT INTO runs (started_at, finished_at, status, note) VALUES (?, ?, 'ok', ?)",
        (rows[0]["captured_at"], rows[0]["captured_at"], note),
    ).lastrowid
    cols = list(rows[0].keys())
    con.executemany(
        f"INSERT INTO snapshots (run_id, {', '.join(cols)}) VALUES (?, {', '.join('?' * len(cols))})",
        [[run_id, *[r[c] for c in cols]] for r in rows],
    )
    con.commit()
    return len(rows)


def summary(rows):
    shows = sorted({(r["show_date"], r["show_time"], r["event_name"]) for r in rows})
    return f"{rows[0]['show_date']}: {len(shows)} shows, {len(rows)} rows" if rows else "no matching shows"


def parse_har(path):
    _, dcfg = load_cfg()
    con = db_connect(); ensure_columns(con)
    har = json.loads(Path(path).read_text(encoding="utf-8"))
    for e in har["log"]["entries"]:
        if API in e["request"]["url"] and e["response"]["status"] == 200:
            captured = datetime.fromisoformat(e["startedDateTime"].replace("Z", "+00:00")).astimezone(IST)
            rows = parse_payload(json.loads(e["response"]["content"]["text"]), captured, dcfg)
            n = store(con, rows, "district HAR")
            print(("imported " if n else "skipped  ") + summary(rows))


def capture(proxy=None):
    """Open District's cinema page in Edge like a visitor and capture each date's sessions JSON."""
    from playwright.sync_api import sync_playwright

    cfg, dcfg = load_cfg()
    con = db_connect(); ensure_columns(con)
    url, cid = dcfg["cinema_url"], str(dcfg["cinema_id"])
    got = {}  # date -> payload

    def on_response(r):
        if API in r.url and r.status == 200:
            try:
                got[r.url.split("date=")[1][:10]] = r.json()
            except Exception:
                pass

    heavy = set(dcfg.get("skip_resource_types", ["image", "font", "media"]))
    used = {"bytes": 0, "requests": 0, "skipped": 0}   # rough data use through the proxy

    def on_finished(req):
        try:
            sz = req.sizes()
            used["bytes"] += sz["responseBodySize"] + sz["responseHeadersSize"] \
                + sz["requestBodySize"] + sz["requestHeadersSize"]
            used["requests"] += 1
        except Exception:
            pass

    def skip_heavy(route):
        if route.request.resource_type in heavy:      # pictures, fonts and video aren't needed for prices
            used["skipped"] += 1
            return route.abort()
        return route.continue_()

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(PROFILE_DIR) + "_district", channel=cfg.get("browser_channel", "msedge"),
            headless=dcfg.get("headless", False), viewport={"width": 1366, "height": 768},
            locale="en-IN", timezone_id="Asia/Kolkata", proxy=proxy,
            args=["--start-minimized"] if cfg.get("start_minimized") else [],
        )
        if heavy:
            ctx.route("**/*", skip_heavy)
        ctx.on("requestfinished", on_finished)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.on("response", on_response)
        try:
            resp = page.goto(url, wait_until="domcontentloaded")
            code = resp.status if resp else None
            if code in (401, 403, 429, 503):
                print(f"BLOCKED by site (HTTP {code}, {page.title()!r}). Stopping - no workarounds."); return 1
            for _ in range(30):                          # first date loads by itself
                if got:
                    break
                page.wait_for_timeout(500)
            title = page.title()
            if "blocked" in title.lower() or "attention required" in title.lower():
                print(f"BLOCKED by site ({title!r}). Stopping - no workarounds."); return 1

            today = datetime.now(IST).date()
            dates = next((v["data"]["sessionDates"] for v in got.values() if v.get("data")), None) \
                or [(today + timedelta(days=i)).isoformat() for i in range(7)]

            # robots.txt disallows query-string URLs (/*?), so we never request ?fromdate= pages or the
            # API ourselves: we click the date tabs like a visitor and keep what the page itself loads.
            tried = set()
            while True:
                # once any response has arrived, use District's own full date list
                listed = next((v["data"]["sessionDates"] for v in got.values()
                               if v and v.get("data") and v["data"].get("sessionDates")), None)
                date = next((d for d in (listed or dates) if d not in got and d not in tried), None)
                if date is None:
                    break
                tried.add(date)
                page.wait_for_timeout(int(dcfg.get("gap_seconds", 2) * 1000))
                day = str(int(date[8:10]))
                try:
                    page.get_by_text(re.compile(rf"^\s*{day}\s*$")).first.click(timeout=8000)
                except Exception:
                    print(f"  {date}: date tab '{day}' not found on page - skipped")
                    continue
                for _ in range(20):                      # wait up to ~10 s for the page's own call
                    if date in got:
                        break
                    page.wait_for_timeout(500)
                if date not in got:
                    print(f"  {date}: clicked, but no sessions data seen")
        finally:
            ctx.close()
            print(f"Data used: {used['bytes'] / 1e6:.1f} MB in {used['requests']} requests"
                  f" ({used['skipped']} pictures/fonts/videos skipped).")

    if not any(got.values()):
        print(f"No data captured (HTTP {code}, page title {title!r})."); return 1

    now = datetime.now(IST)
    for date in sorted(got):
        if not got[date]:
            continue
        save_raw(got[date], f"district_{cid}_{date.replace('-', '')}")
        rows = parse_payload(got[date], now, dcfg)
        store(con, rows, "district capture")
        print("  " + summary(rows))
    print(f"District capture done: {len([d for d in got if got[d]])} dates.")
    return 0


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--parse-har")
    a = ap.parse_args()
    if a.parse_har:
        sys.exit(parse_har(a.parse_har))
    proxy = proxy_settings()
    if not proxy:
        sys.exit(capture())
    print("Using the proxy from config.json." if load_cfg()[1].get("proxy", {}).get("server") else "Using the proxy from GitHub secrets.")
    try:
        code = capture(proxy)
    except Exception as e:
        sys.exit(f"Capture failed: {type(e).__name__}: {redact(str(e), proxy)}")
    sys.exit(code)
