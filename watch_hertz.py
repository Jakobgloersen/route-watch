#!/usr/bin/env python3
"""Watch one-way relocation deals from Trondheim to Oslo / Fredrikstad / Sarpsborg / Moss.

Sources:
  hertz   hertzfreerider.no: free one-way rental cars (public JSON feed)
  imoova  imoova.com: camper relocations, about EUR 1/night plus a booking fee (public table page)
  indie   indiecampers.com: discounted one-way camper deals (public deals page)
  hjemferd hjemferd.no: free return cars from companies and private people (public car list)
  leiebilretur leiebilretur.no: return cars from rental companies (public JSON list)

Remembers what it has already reported (seen.json) and alerts once per new match:
a macOS notification on the Mac. On GitHub Actions, matches are written to NEW_CARS_FILE
and opened as an issue, which GitHub emails to you. If a site changes so the watcher can
no longer read it, that is written to PROBLEMS_FILE and opened as an issue too.

It also logs when every Hertz route in Norway appears and disappears (HISTORY_FILE), to learn
when Hertz posts cars and how fast they are taken. `--history` prints a summary of that log.
"""
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

# --- settings -------------------------------------------------------------
# Hjemferd uses free-text place names, so nearby places are listed too
FROM_KEYWORDS = ["TRONDHEIM", "HEIMDAL", "STJØRDAL", "VÆRNES", "MALVIK", "MELHUS"]
TO_KEYWORDS = ["OSLO", "GARDERMOEN", "FREDRIKSTAD", "SARPSBORG", "MOSS"]  # OSLO includes Oslo Lufthavn
ROUTE_LABEL = "Trondheim → Oslo/Fredrikstad/Sarpsborg/Moss"
SLOW_SOURCE_MINUTES = 5    # on the Mac, check the other sites at most this often (Hertz runs every time)
# --------------------------------------------------------------------------

HERTZ_API = "https://hertzfreerider.no/api/transport-routes/?country=NORWAY"
HERTZ_SITE = "https://hertzfreerider.no/no-no/"
IMOOVA_TABLE = "https://www.imoova.com/relocations/table/europe"
INDIE_DEALS = "https://indiecampers.com/deals?pick_up_location={}"
INDIE_PICKUPS = ["trondheim-offers"]
HJEMFERD = "https://www.hjemferd.no"
LEIEBILRETUR = "https://www.leiebilretur.no"
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131 Safari/537.36"

HERE = Path(__file__).resolve().parent
SEEN_FILE = HERE / os.environ.get("SEEN_FILE", "seen.json")
LAST_CHECK_FILE = HERE / "last_checked.json"   # Mac only: when the slow sources were last checked
LOG_FILE = HERE / "watch.log"
NEW_CARS_FILE = os.environ.get("NEW_CARS_FILE", "")
PROBLEMS_FILE = os.environ.get("PROBLEMS_FILE", "")
HISTORY_FILE = HERE / os.environ.get("HISTORY_FILE", "hertz_history_local.json")
OSLO = ZoneInfo("Europe/Oslo")
hertz_routes = []   # every route from the last Hertz fetch, for the history log


class SourceBroken(Exception):
    """The site answered, but not in the shape we expect: the watcher needs fixing."""


def log(msg):
    print(msg)
    with LOG_FILE.open("a") as f:
        f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}\n")


def get(url, accept="text/html"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": accept, "Accept-Language": "en"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return r.read().decode("utf-8", errors="replace")
    except urllib.error.HTTPError as e:
        if 400 <= e.code < 500 and e.code != 429:  # blocked or page moved; 5xx/429 are usually temporary
            raise SourceBroken(f"HTTP {e.code} from {url}") from e
        raise


def matches(name, extra, keywords):
    text = f"{name or ''} {extra or ''}".upper()
    return any(k in text for k in keywords)


def fmt_time(ts):
    try:
        return datetime.fromisoformat(ts).strftime("%d.%m %H:%M")
    except (TypeError, ValueError):
        return str(ts)


def fmt_date(ts):
    try:
        return datetime.fromisoformat(ts).strftime("%d.%m")
    except (TypeError, ValueError):
        return str(ts)


def money(cents, currency):
    amount = f"{cents / 100:g}"
    return f"€{amount}" if currency == "EUR" else f"{amount} {currency}"


def match(key, source, route, msg, link):
    return {"key": key, "source": source, "route": route, "msg": msg, "link": link}


# --- sources --------------------------------------------------------------

def check_hertz():
    groups = json.loads(get(HERTZ_API, "application/json"))
    if not isinstance(groups, list):
        raise SourceBroken("hertz: unexpected response from the route feed")
    routes = [r for g in groups for r in g.get("routes", [])]
    hertz_routes[:] = routes
    found = []
    for r in routes:
        p, d = r["pickupLocation"], r["returnLocation"]
        if matches(p["name"], p.get("city"), FROM_KEYWORDS) and matches(d["name"], d.get("city"), TO_KEYWORDS):
            found.append(match(
                f"hertz:{r['id']}", "Hertz Freerider", f"{p['name'].title()} → {d['name'].title()}",
                f"{r.get('carModel', '?')}. Hent fra {fmt_time(r.get('availableAt'))}, "
                f"lever innen {fmt_time(r.get('latestReturn'))}. Gratis.",
                HERTZ_SITE))
    return found, f"{len(routes)} routes"


def _js_string(raw):
    try:
        return json.loads(f'"{raw}"')
    except ValueError:
        return raw


def check_imoova():
    page = get(IMOOVA_TABLE)
    items = []
    # The page embeds every listed relocation as {__typename:"RelocationTableItem",key:value,...}
    for m in re.finditer(r'\{__typename:"RelocationTableItem",(.*?)\}', page):
        body = m.group(1)
        item = {k: _js_string(v) for k, v in re.findall(r'(\w+):"((?:[^"\\]|\\.)*)"', body)}
        item.update({k: int(v) for k, v in re.findall(r'(\w+):(-?\d+)(?=,|$)', body)})
        items.append(item)
    if not items:
        raise SourceBroken("imoova: no relocations found on the table page (page layout changed?)")
    found = []
    for r in items:
        if not (matches(r.get("departure_city_name"), r.get("departure_city_slug"), FROM_KEYWORDS)
                and matches(r.get("delivery_city_name"), r.get("delivery_city_slug"), TO_KEYWORDS)):
            continue
        cur = r.get("currency", "EUR")
        unit = {"NIGHT": "natt", "DAY": "døgn"}.get(r.get("hire_unit_type"), "dag")
        found.append(match(
            f"imoova:{r['reference']}", "Imoova", f"{r['departure_city_name']} → {r['delivery_city_name']}",
            f"{r.get('vehicle_name', '?')} ({r.get('vehicle_seatbelts', '?')} seter). "
            f"Ledig {fmt_date(r.get('available_from_date'))}–{fmt_date(r.get('available_to_date'))}, "
            f"{r.get('relocation_units', '?')}+{r.get('extra_units', 0)} netter. "
            f"{money(r.get('hire_unit_rate', 0), cur)}/{unit} + {money(r.get('booking_fee_amount', 0), cur)} bookinggebyr.",
            f"https://www.imoova.com/relocations/europe/{r['departure_city_slug']}-to-{r['delivery_city_slug']}/{r['reference']}"))
    return found, f"{len(items)} relocations"


def check_indie():
    found, total = [], 0
    for pickup in INDIE_PICKUPS:
        page = get(INDIE_DEALS.format(pickup))
        chunks = re.findall(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', page, flags=re.S)
        payload = "".join(_js_string(c) for c in chunks)
        i = payload.find('"initialSearch":')
        if i < 0:
            raise SourceBroken("indie: deals data not found on the deals page (page layout changed?)")
        search, _ = json.JSONDecoder().raw_decode(payload, i + len('"initialSearch":'))
        listings = (search.get("results") or {}).get("listings")
        if listings is None:
            raise SourceBroken(f"indie: deals page returned no results block ({search.get('kind')})")
        for l in listings:
            total += 1
            pick, drop = l.get("pick_up_location", ""), l.get("drop_off_location", "")
            if not (matches(pick, "", FROM_KEYWORDS) and matches(drop, "", TO_KEYWORDS)):
                continue
            for d in l.get("deals", []):
                dr = d.get("date_range", {})
                van = d.get("van_category", "?").replace("-", " ").title()
                found.append(match(
                    f"indie:{pick}:{drop}:{d.get('van_category')}:{dr.get('earliest_checkin')}",
                    "Indie Campers", f"{pick.replace('-offers', '').title()} → {drop.title()}",
                    f"{van} ({d.get('passengers', '?')} pers.). Fra €{d.get('price_range', {}).get('min', '?')}/natt, "
                    f"{fmt_date(dr.get('earliest_checkin'))}–{fmt_date(dr.get('latest_checkout'))}, "
                    f"maks {d.get('max_nights', '?')} netter.",
                    f"https://indiecampers.com/deals?pick_up_location={pick}&drop_off_location={drop}"))
    return found, f"{total} deals from {', '.join(INDIE_PICKUPS)}"


def _text(fragment):
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", " ", fragment))).strip()


def check_hjemferd():
    page = get(f"{HJEMFERD}/finn-bil")
    if "hfPublicCarGrid" not in page:
        raise SourceBroken("hjemferd: car list not found on /finn-bil (page layout changed?)")
    starts = list(re.finditer(r'<div\s+id="returbil-(\d+)"', page))
    today = datetime.now().date()
    found = []
    for n, m in enumerate(starts):
        car_id = m.group(1)
        block = page[m.start(): starts[n + 1].start() if n + 1 < len(starts) else len(page)]
        route = re.search(r'class="hf-car-card__route">(.*?)</div>', block, re.S)
        places = [_text(x) for x in re.findall(r"<span>(.*?)</span>", route.group(1), re.S)] if route else []
        if len(places) < 2:
            raise SourceBroken(f"hjemferd: could not read the route of car {car_id} (page layout changed?)")
        frm, to = places[0], places[1]
        if not (matches(frm, "", FROM_KEYWORDS) and matches(to, "", TO_KEYWORDS)):
            continue

        def field(label):  # "<dt>… label</dt><dd>value</dd>" in the detail view
            f = re.search(label + r"\s*</dt>\s*<dd>(.*?)</dd>", block, re.S)
            return _text(f.group(1)) if f else "?"

        before = field("Må hentes før")
        try:
            if datetime.strptime(before, "%d.%m.%Y").date() < today:
                continue  # expired listings stay on the page for a while
        except ValueError:
            pass
        costs = list(dict.fromkeys(_text(x) for x in re.findall(r'class="hf-card-cost">(.*?)</span>', block, re.S)))
        share = re.search(r'data-share-path="([^"]+)"', block)
        found.append(match(
            f"hjemferd:{car_id}", "Hjemferd", f"{frm} → {to}",
            f"{field('Biltype')}, {field('Girkasse').lower()}, {field('Antall seter')} seter. "
            f"Ledig fra {field('Ledig fra')}, må hentes før {before}. "
            f"Inkludert: {', '.join(costs) if costs else 'ingenting'}. Gratis (biltilbyder må godkjenne).",
            HJEMFERD + (share.group(1) if share else "/finn-bil")))
    return found, f"{len(starts)} cars"


def check_leiebilretur():
    jobs = json.loads(get(f"{LEIEBILRETUR}/headless/jobs/", "application/json"))
    if not isinstance(jobs, list):
        raise SourceBroken("leiebilretur: unexpected response from /headless/jobs/")
    stale_before = datetime.now().timestamp() - 7 * 86400  # the list keeps old cars from years back
    found = []
    for j in jobs:
        p, d = j.get("pickupFrom") or {}, j.get("deliverTo") or {}
        place = lambda x: " ".join(str(x.get(k) or "") for k in ("name", "line1", "city"))
        if not (matches(place(p), "", FROM_KEYWORDS) and matches(place(d), "", TO_KEYWORDS)):
            continue
        try:
            if datetime.fromisoformat(j["availableForPickup"]).timestamp() < stale_before:
                continue
        except (KeyError, TypeError, ValueError):
            pass
        extra = " ".join((j.get("extraInfo") or "").split())
        found.append(match(
            f"leiebilretur:{j['id']}", "Leiebilretur",
            f"{(p.get('city') or p.get('name') or '?').title()} → {(d.get('city') or d.get('name') or '?').title()}",
            f"{j.get('seats', '?')} seter. Hentes fra {fmt_time(j.get('availableForPickup'))}. "
            f"Gratis drivstoff: {'ja' if j.get('freeFuel') else 'nei'}. Admin-gebyr: {j.get('adminFee', 0)} kr."
            + (f" {extra}" if extra else ""),
            LEIEBILRETUR))
    return found, f"{len(jobs)} cars"


SOURCES = {"hertz": check_hertz, "imoova": check_imoova, "indie": check_indie,
           "hjemferd": check_hjemferd, "leiebilretur": check_leiebilretur}
SLOW_SOURCES = ["imoova", "indie", "hjemferd", "leiebilretur"]


# --- alerts -----------------------------------------------------------------

def notify_mac(title, message):
    if not shutil.which("osascript"):  # not on a Mac (e.g. GitHub Actions)
        return
    q = lambda s: json.dumps(s, ensure_ascii=False)  # AppleScript understands \" and \\ but not \uXXXX
    script = f"display notification {q(message)} with title {q(title)} sound name \"Glass\""
    subprocess.run(["osascript", "-e", script], check=False)


def write_file(path, title, lines):
    if path:
        Path(path).write_text(title + "\n" + "\n".join(lines) + "\n")


def now_oslo():
    return datetime.now(OSLO).strftime("%Y-%m-%d %H:%M")


def record_history(routes, prev_check):
    """Note when each Hertz route first appears and when it is gone (booked or expired)."""
    if not routes:  # an empty feed is more likely a hiccup than every car being taken
        return
    first_run = not HISTORY_FILE.exists()
    hist = {} if first_run else json.loads(HISTORY_FILE.read_text())
    now = now_oslo()
    live = {str(r["id"]): r for r in routes}
    for rid, r in live.items():
        if rid not in hist:
            hist[rid] = {
                "offer": r.get("transportOfferId"),
                "from": r["pickupLocation"]["name"], "to": r["returnLocation"]["name"],
                "available": r.get("availableAt"), "latest_return": r.get("latestReturn"),
                # routes already listed when logging started have no known posting time
                "first_seen": None if first_run else now,
            }
            if prev_check and not first_run:
                hist[rid]["after"] = prev_check  # posted between this check and first_seen
        hist[rid].pop("gone", None)
    for rid, h in hist.items():
        if rid not in live and "gone" not in h:
            h["gone"] = now
    HISTORY_FILE.write_text(json.dumps(hist, ensure_ascii=False, indent=0, sort_keys=True))


def show_history():
    hist = json.loads(HISTORY_FILE.read_text()) if HISTORY_FILE.exists() else {}
    offers = {}  # one car is offered as several routes; count each car once
    for h in hist.values():
        if h.get("first_seen"):
            offers.setdefault(h["offer"], h)
    print(f"{len(offers)} cars posted since logging started ({HISTORY_FILE.name})")
    if not offers:
        return
    days = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"]
    by_day, by_hour, minutes_to_gone = {}, {}, []
    for h in offers.values():
        t = datetime.strptime(h["first_seen"], "%Y-%m-%d %H:%M")
        by_day[days[t.weekday()]] = by_day.get(days[t.weekday()], 0) + 1
        by_hour[t.hour] = by_hour.get(t.hour, 0) + 1
    for o, h in offers.items():
        gone = [x.get("gone") for x in hist.values() if x["offer"] == o]
        if gone and all(gone):  # every route for this car has disappeared
            delta = datetime.strptime(max(gone), "%Y-%m-%d %H:%M") - datetime.strptime(h["first_seen"], "%Y-%m-%d %H:%M")
            minutes_to_gone.append(delta.total_seconds() / 60)
    print("By weekday: " + ", ".join(f"{d} {by_day[d]}" for d in days if d in by_day))
    print("By hour (Oslo time):")
    for hr in sorted(by_hour):
        print(f"  {hr:02d}:00  {'#' * by_hour[hr]} {by_hour[hr]}")
    if minutes_to_gone:
        minutes_to_gone.sort()
        print(f"Gone after: median {minutes_to_gone[len(minutes_to_gone) // 2]:.0f} min, "
              f"fastest {minutes_to_gone[0]:.0f} min ({len(minutes_to_gone)} cars)")


def sources_to_run():
    if os.environ.get("SOURCES"):  # GitHub Actions picks the sources per schedule
        return [s.strip() for s in os.environ["SOURCES"].split(",") if s.strip() in SOURCES], None
    last = json.loads(LAST_CHECK_FILE.read_text()) if LAST_CHECK_FILE.exists() else {}
    now = time.time()
    due = [s for s in SLOW_SOURCES if now - last.get(s, 0) >= SLOW_SOURCE_MINUTES * 60 - 30]
    return ["hertz"] + due, last


def main():
    if "--test" in sys.argv:
        notify_mac("Route watch (test)", f"Notifications work. Example: {ROUTE_LABEL}")
        write_file(NEW_CARS_FILE, "Route watch: test alert",
                   [f"- This is a test. Alerts for {ROUTE_LABEL} will look like this.",
                    f"\nSources: {HERTZ_SITE} · https://www.imoova.com · https://indiecampers.com/deals"])
        print("Test notification sent.")
        return

    if "--history" in sys.argv:
        show_history()
        return

    run, last = sources_to_run()
    prev_hertz = last.get("hertz") if last else None
    seen = set(json.loads(SEEN_FILE.read_text())) if SEEN_FILE.exists() else set()
    new, problems, summary = [], [], []
    for name in run:
        if last is not None:
            last[name] = time.time()
        try:
            found, info = SOURCES[name]()
            if name == "hertz":
                # forget Hertz cars that are no longer listed, so a cancelled booking that comes back alerts again
                listed = {m["key"] for m in found}
                seen -= {k for k in seen if k.startswith("hertz:") and k not in listed}
                prev = datetime.fromtimestamp(prev_hertz, OSLO).strftime("%Y-%m-%d %H:%M") if prev_hertz else None
                record_history(hertz_routes, prev)
        except SourceBroken as e:
            problems.append(f"- **{name}**: {e}")
            summary.append(f"{name}: PROBLEM")
            log(f"PROBLEM {e}")
            continue
        except Exception as e:  # network hiccup etc.: try again next run
            summary.append(f"{name}: fetch failed ({e})")
            continue
        fresh = [m for m in found if m["key"] not in seen]
        for m in fresh:
            notify_mac(f"{m['source']}: {m['route']}", m["msg"])
            log(f"NEW  {m['source']}: {m['route']} | {m['msg']} | {m['link']}")
            seen.add(m["key"])
        new += fresh
        summary.append(f"{name}: {info}, {len(found)} matching, {len(fresh)} new")

    SEEN_FILE.write_text(json.dumps(sorted(seen)))
    if last is not None:
        LAST_CHECK_FILE.write_text(json.dumps(last))
    if new:
        write_file(NEW_CARS_FILE, f"🚗 {len(new)} new relocation(s) {ROUTE_LABEL}",
                   [f"- **{m['source']}: {m['route']}**: {m['msg']} [Open]({m['link']})" for m in new])
    if problems:
        write_file(PROBLEMS_FILE, "Route watch: a site can no longer be read",
                   problems + ["\nThe watcher keeps running for the other sites. This needs a fix in watch_hertz.py."])
    log("; ".join(summary))


if __name__ == "__main__":
    main()
