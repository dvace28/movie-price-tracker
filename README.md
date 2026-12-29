# Movie price tracker

Records ticket prices and seat availability at one cinema over time, to see when prices rise and fall.

## How it works
- `district.py` opens the cinema's page on District in Microsoft Edge (via Playwright), clicks each available date with a 2-second gap, and keeps the show data the page itself loads.
- Each run saves one timestamped row per show and seat class to `prices.db` (SQLite): price, seats available and total seats.
- If the site blocks the browser, the script stops. It does not try to get around blocks.

## Setup
```
python -m venv .venv
.venv\Scripts\pip install -r requirements.txt
```
Microsoft Edge must be installed.

## Run
```
.venv\Scripts\python district.py                          # one capture, about a minute
.venv\Scripts\python district.py --parse-har <file.har>   # import a HAR saved from District
.venv\Scripts\python tracker.py --parse-har <file.har>    # import a HAR saved from BookMyShow
.venv\Scripts\python report.py                            # latest prices and changes
```
`tracker.py` without arguments tries a live BookMyShow capture, which that site blocks, so use HAR imports there.

## Settings (`config.json`, `district` section)
- `cinema_url`, `cinema_id`: the cinema to open
- `track_movies`: films to save (matches part of the name); leave it empty (`[]`) to save every film
- `headless`: `true` runs without a visible window
- `gap_seconds`: wait between date clicks
- `skip_resource_types`: resource types the browser doesn't download, to save proxy data (default `[]`, which loads everything; `["image", "font", "media"]` saves about 20%)

Never upload HAR files: they can contain login cookies.
