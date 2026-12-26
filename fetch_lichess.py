"""Fetch ratings and recent games for a Lichess account from the public Lichess API.

Run from cron; writes lichess.json next to this file for the dashboard to serve.
"""
import datetime as dt
import json
import os
from pathlib import Path

import requests

API = "https://lichess.org/api"
USER = os.environ.get("LICHESS_USER", "pascal345")
OUT = Path(__file__).parent / "lichess.json"
PERFS = ["bullet", "blitz", "rapid", "classical"]
GAMES = 6

session = requests.Session()
# Lichess 404s requests from generic clients; it asks API users to identify themselves
session.headers["User-Agent"] = "tvdashboard (github.com/youngjames2002/tvdashboard)"


def get(path, **kwargs):
    resp = session.get(f"{API}{path}", timeout=15, **kwargs)
    resp.raise_for_status()
    return resp


def profile():
    user = get(f"/user/{USER}").json()
    perfs = user.get("perfs", {})
    ratings = [
        {"perf": p, "rating": perfs[p]["rating"], "prog": perfs[p].get("prog", 0), "prov": perfs[p].get("prov", False)}
        for p in PERFS if perfs.get(p, {}).get("games")
    ]
    return {"ratings": ratings, "playing": "playing" in user}  # "playing" is only present mid-game


def summarise(game):
    players = game["players"]
    colour = "white" if players["white"].get("user", {}).get("id") == USER.lower() else "black"
    them = players["black" if colour == "white" else "white"]
    winner = game.get("winner")  # absent on draws
    return {
        "date": dt.datetime.fromtimestamp(game["lastMoveAt"] / 1000, dt.timezone.utc).isoformat(),
        "speed": game["speed"],
        "colour": colour,
        "opponent": them.get("user", {}).get("name") or f"AI lvl {them.get('aiLevel', '?')}",
        "opp_rating": them.get("rating"),
        "rating_diff": players[colour].get("ratingDiff"),
        "outcome": "D" if not winner else "W" if winner == colour else "L",
    }


def recent_games():
    # a few extra in case some were aborted; the endpoint streams, so this stays cheap
    resp = get(f"/games/user/{USER}", params={"max": GAMES + 3, "moves": "false", "ongoing": "false"},
               headers={"Accept": "application/x-ndjson"})
    games = [json.loads(line) for line in resp.text.splitlines() if line.strip()]
    return [summarise(g) for g in games if g["status"] not in ("aborted", "noStart")][:GAMES]


def main():
    previous = json.loads(OUT.read_text()) if OUT.exists() else {}

    payload = {"fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(), "user": USER, "stale": False}

    # sequential on purpose: Lichess asks for one request at a time
    try:
        payload.update(profile())
        print("ok    profile")
    except Exception as exc:  # one bad call shouldn't wipe the other
        print(f"FAIL  profile: {exc}")
        payload.update(ratings=previous.get("ratings", []), playing=False, stale=True)
    try:
        payload["games"] = recent_games()
        print("ok    games")
    except Exception as exc:
        print(f"FAIL  games: {exc}")
        payload.update(games=previous.get("games", []), stale=True)

    tmp = OUT.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, indent=2))
    os.replace(tmp, OUT)  # atomic: the API never reads a half-written file


if __name__ == "__main__":
    main()
