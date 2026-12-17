"""
Show what the tracker has collected.

    .venv\\Scripts\\python report.py          # latest prices + every price change seen
"""
import sqlite3
from pathlib import Path

DB = Path(__file__).resolve().parent / "prices.db"
AVAIL = {"3": "available", "2": "filling", "1": "almost full", "0": "sold out"}


def main():
    con = sqlite3.connect(DB)
    con.row_factory = sqlite3.Row

    runs = con.execute("SELECT id, started_at, status, note FROM runs ORDER BY id DESC LIMIT 10").fetchall()
    print("Recent runs:")
    for r in runs:
        print(f"  #{r['id']}  {r['started_at']}  {r['status']}  {r['note'] or ''}")

    print("\nLatest prices per show:")
    latest = con.execute("""
        SELECT s.* FROM snapshots s
        JOIN (SELECT venue_code, session_id, category_code, MAX(captured_at) mx FROM snapshots
              GROUP BY venue_code, session_id, category_code) l
          ON s.venue_code = l.venue_code AND s.session_id = l.session_id AND s.category_code = l.category_code AND s.captured_at = l.mx
        ORDER BY s.venue_code, s.event_code, s.show_datetime, s.price
    """).fetchall()
    current = None
    for r in latest:
        key = (r["venue_code"], r["event_code"], r["show_date"], r["show_time"])
        if key[:2] != (current or (None, None))[:2]:
            print(f"\n== {r['venue_name']} | {r['event_name']}")
        if key != current:
            current = key
            print(f"\n  {r['show_date']} {r['show_time']}  (checked {r['captured_at']}, "
                  f"{r['minutes_to_show']} min before show)")
        print(f"    {r['category_name']:<22} Rs {r['price']:>8.0f}   {AVAIL.get(r['avail_status'], r['avail_status'])}")

    print("\nPrice / availability changes:")
    hist = con.execute("""
        SELECT venue_code, event_name, show_date, show_time, category_name, session_id, category_code,
               captured_at, minutes_to_show, price, avail_status
        FROM snapshots ORDER BY venue_code, session_id, category_code, captured_at
    """).fetchall()
    prev, changes = {}, 0
    for r in hist:
        k = (r["venue_code"], r["session_id"], r["category_code"])
        if k in prev:
            p = prev[k]
            if p["price"] != r["price"] or p["avail_status"] != r["avail_status"]:
                changes += 1
                print(f"  {r['venue_code']} {r['show_date']} {r['show_time']} {r['category_name']:<22} "
                      f"Rs {p['price']:.0f} -> {r['price']:.0f}, "
                      f"{AVAIL.get(p['avail_status'])} -> {AVAIL.get(r['avail_status'])} "
                      f"at {r['captured_at']} ({r['minutes_to_show']} min before)")
        prev[k] = r
    if not changes:
        print("  none yet (need more runs)")


if __name__ == "__main__":
    main()
