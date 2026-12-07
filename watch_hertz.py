#!/usr/bin/env python3
"""Watch hertzfreerider.no for relocation cars Trondheim -> Oslo / Fredrikstad / Sarpsborg / Moss.

Polls the site's public JSON feed, remembers which routes it has already
reported (seen.json), and sends a macOS notification for each new match.
On GitHub Actions, new matches are written to NEW_CARS_FILE and opened as an issue.
"""
import json
import os
import shutil
import subprocess
import sys
import urllib.request
from datetime import datetime
from pathlib import Path

# --- settings -------------------------------------------------------------
FROM_KEYWORDS = ["TRONDHEIM"]            # matches TRONDHEIM SLUPPEN + TRONDHEIM LUFTHAVN (Værnes)
TO_KEYWORDS = ["OSLO", "FREDRIKSTAD", "SARPSBORG", "MOSS"] # OSLO matches all Oslo stations incl. OSLO LUFTHAVN (Gardermoen)
# --------------------------------------------------------------------------

API = "https://hertzfreerider.no/api/transport-routes/?country=NORWAY"
SITE = "https://hertzfreerider.no/no-no/"
HERE = Path(__file__).resolve().parent
SEEN_FILE = HERE / os.environ.get("SEEN_FILE", "seen.json")
LOG_FILE = HERE / "watch.log"
NEW_CARS_FILE = os.environ.get("NEW_CARS_FILE", "")  # GitHub: new cars are written here and turned into an issue (= email)


def log(msg):
    print(msg)
    with LOG_FILE.open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")


def loc_matches(loc, keywords):
    text = f"{loc.get('name', '')} {loc.get('city', '')}".upper()
    return any(k in text for k in keywords)


def fmt(ts):
    try:
        return datetime.fromisoformat(ts).strftime("%d.%m %H:%M")
    except (TypeError, ValueError):
        return str(ts)


def notify_mac(title, message):
    if not shutil.which("osascript"):  # not on a Mac (e.g. GitHub Actions)
        return
    q = lambda s: json.dumps(s, ensure_ascii=False)  # AppleScript understands \" and \\ but not \uXXXX
    script = f"display notification {q(message)} with title {q(title)} sound name \"Glass\""
    subprocess.run(["osascript", "-e", script], check=False)


def write_new_cars(lines, title):
    if NEW_CARS_FILE:
        Path(NEW_CARS_FILE).write_text(title + "\n" + "\n".join(lines) + f"\n\nBook: {SITE}\n")


def main():
    test = "--test" in sys.argv
    if test:
        notify_mac("Hertz Freerider (test)", "Notifications work. TRONDHEIM SLUPPEN → OSLO SENTRUM, example car")
        write_new_cars(["- This is a test. Alerts for Trondheim -> Oslo/Fredrikstad/Sarpsborg/Moss cars will look like this."],
                       "Hertz Freerider: test alert")
        print("Test notification sent.")
        return

    req = urllib.request.Request(API, headers={"User-Agent": "Mozilla/5.0", "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            groups = json.load(r)
    except Exception as e:
        log(f"fetch failed: {e}")
        return

    seen = set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()
    matches = []
    for g in groups:
        for route in g.get("routes", []):
            if loc_matches(route["pickupLocation"], FROM_KEYWORDS) and loc_matches(route["returnLocation"], TO_KEYWORDS):
                matches.append(route)

    new = [r for r in matches if str(r["id"]) not in seen]
    for r in new:
        title = f"Hertz Freerider: {r['pickupLocation']['name'].title()} → {r['returnLocation']['name'].title()}"
        msg = f"{r.get('carModel', '?')}. Hent fra {fmt(r.get('availableAt'))}, lever innen {fmt(r.get('latestReturn'))}"
        notify_mac(title, msg)
        log(f"NEW  {title} | {msg} | id={r['id']}")
        seen.add(str(r["id"]))
    if new:
        lines = [f"- **{r['pickupLocation']['name'].title()} → {r['returnLocation']['name'].title()}**: "
                 f"{r.get('carModel', '?')}. Hent fra {fmt(r.get('availableAt'))}, lever innen {fmt(r.get('latestReturn'))}"
                 for r in new]
        write_new_cars(lines, f"🚗 {len(new)} new Hertz Freerider car(s) Trondheim → Oslo/Fredrikstad/Sarpsborg/Moss")

    SEEN_FILE.write_text(json.dumps(sorted(seen)))
    log(f"ok: {sum(len(g.get('routes', [])) for g in groups)} routes, {len(matches)} matching, {len(new)} new")


if __name__ == "__main__":
    main()
