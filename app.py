import datetime as dt
import os
import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from urllib.parse import quote

import icalendar
import recurring_ical_events
import requests
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

import fetch_lichess
import fetch_sports

ICAL_URL = os.environ["GCAL_ICAL_URL"]
BASE_DIR = Path(__file__).parent
SPORTS_FILE = BASE_DIR / "sports.json"
LICHESS_FILE = BASE_DIR / "lichess.json"
# sets.db is kept up to date by playerDashboard's daily start.gg sync on this same server
SMASH_DB = Path(os.environ.get("SMASH_DB", "/var/www/pascal-dashboard/sets.db"))
MUSIC_DIR = Path(os.environ.get("MUSIC_DIR", BASE_DIR / "music"))
REFRESH_COOLDOWN = 30

app = FastAPI()
app.mount("/music", StaticFiles(directory=MUSIC_DIR, check_dir=False), name="music")


def _sort_key(start, tz):
    return start if isinstance(start, dt.datetime) else dt.datetime.combine(start, dt.time.min, tz)


@app.get("/events")
def get_events(days: int = 30, limit: int = 10):
    try:
        resp = requests.get(ICAL_URL, timeout=15)
        resp.raise_for_status()
    except requests.RequestException as exc:
        raise HTTPException(status_code=502, detail=f"Calendar fetch failed: {exc}")

    cal = icalendar.Calendar.from_ical(resp.content)
    now = dt.datetime.now().astimezone()
    occurrences = recurring_ical_events.of(cal).between(now, now + dt.timedelta(days=days))
    occurrences = sorted(occurrences, key=lambda ev: _sort_key(ev["DTSTART"].dt, now.tzinfo))[:limit]

    events = []
    for ev in occurrences:
        start = ev["DTSTART"].dt
        all_day = not isinstance(start, dt.datetime)
        events.append({
            "start": start.isoformat() if all_day else start.astimezone(now.tzinfo).isoformat(),
            "all_day": all_day,
            "summary": str(ev.get("SUMMARY", "(no title)")),
        })
    return events


class Refresher:
    """Re-runs a cron fetcher on demand, at most once per cooldown and never concurrently."""

    def __init__(self, fetch):
        self.fetch = fetch
        self.lock = threading.Lock()
        self.last = 0.0

    def __call__(self):
        if time.monotonic() - self.last < REFRESH_COOLDOWN:
            return
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.last = time.monotonic()
            self.fetch()
        finally:
            self.lock.release()


refresh_sports_data = Refresher(fetch_sports.main)
refresh_lichess_data = Refresher(fetch_lichess.main)


def read_generated(path, script):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        raise HTTPException(status_code=503, detail=f"{path.name} not generated yet; run {script}")


@app.get("/sports")
def get_sports():
    return read_generated(SPORTS_FILE, "fetch_sports.py")


@app.post("/sports/refresh")
def refresh_sports():
    refresh_sports_data()
    return get_sports()


@app.get("/lichess")
def get_lichess():
    return read_generated(LICHESS_FILE, "fetch_lichess.py")


@app.post("/lichess/refresh")
def refresh_lichess():
    refresh_lichess_data()
    return get_lichess()


# displayScore looks like "Big Fish! | Pascal 3 - Skadoosh 2"; scores can also be W/L/DQ
SCORE_RE = re.compile(r"^(.*) (\d+|W|L|DQ) - (.*) (\d+|W|L|DQ)$")


def _set_summary(row):
    score_for = score_against = None
    match = SCORE_RE.match(row["score"] or "")
    if match:
        left, right = (match[1], match[2]), (match[3], match[4])
        theirs, mine = (left, right) if left[0] == row["opponent_name"] else (right, left)
        score_for, score_against = mine[1], theirs[1]
    return {
        "round": row["round"],
        "opponent": (row["opponent_name"] or "bye").split(" | ")[-1],  # drop sponsor prefixes
        "score_for": score_for,
        "score_against": score_against,
        "outcome": row["result"],
    }


@app.get("/smash")
def get_smash():
    try:
        conn = sqlite3.connect(f"file:{SMASH_DB}?mode=ro", uri=True)
        conn.row_factory = sqlite3.Row
        latest = conn.execute(
            "SELECT tournament_name FROM sets WHERE completed_at IS NOT NULL ORDER BY completed_at DESC LIMIT 1"
        ).fetchone()
        rows = conn.execute(
            "SELECT * FROM sets WHERE tournament_name = ? AND completed_at IS NOT NULL ORDER BY completed_at",
            (latest["tournament_name"],),
        ).fetchall() if latest else []
        conn.close()
    except sqlite3.Error as exc:
        raise HTTPException(status_code=503, detail=f"Can't read {SMASH_DB}: {exc}")
    if not rows:
        return {"latest": None}

    events = {}
    for row in rows:
        event = events.setdefault(row["event_id"], {
            "name": row["event_name"],
            "entrants": row["event_entrants"],
            "seed": row["seed"],
            "placement": row["placement"],
            "sets": [],
        })
        event["sets"].append(_set_summary(row))
    start = min(row["event_start"] for row in rows)
    return {
        "latest": {
            "tournament": rows[0]["tournament_name"],
            "start": dt.datetime.fromtimestamp(start, dt.timezone.utc).isoformat(),
            # main (biggest) event first
            "events": sorted(events.values(), key=lambda e: e["entrants"] or 0, reverse=True),
        }
    }


@app.get("/playlist")
def get_playlist():
    if not MUSIC_DIR.is_dir():
        return []
    files = sorted(f for f in MUSIC_DIR.iterdir() if f.is_file() and f.suffix.lower() == ".mp3")
    return [{"name": f.name, "url": f"/music/{quote(f.name)}"} for f in files]


@app.get("/")
def index():
    return FileResponse(BASE_DIR / "index.html")