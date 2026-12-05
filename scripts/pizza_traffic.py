"""Pentagon-area pizza foot traffic: Google popular times via Apify (main), public feed and BestTime as fallbacks.

Pure helpers only: the network calls live in fetch_data.fetch_pizza (live readings)
and besttime_setup.py (one-off forecasts). Nothing here spends credits.
"""
import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

VENUES_FILE = Path(__file__).resolve().parent.parent / "data" / "besttime_venues.json"
ET = ZoneInfo("America/New_York")

# Display name → the venue BestTime forecasts. The address picks the branch; a forecast
# made by besttime_setup.py stores its venue_id and usual week under the display name.
PIZZA_VENUES = {
    "We, The Pizza":                     {"name": "We, The Pizza",         "address": "2100 Crystal Dr, Arlington, VA 22202"},
    "Pizzato Pizza":                     {"name": "Pizzato Pizza",         "address": "2632 N Pershing Dr, Arlington, VA 22201"},
    "Papa Johns Pizza":                  {"name": "Papa Johns Pizza",      "address": "1014 S Glebe Rd, Arlington, VA 22204"},
    "Domino's Pizza (Pentagon Closest)": {"name": "Domino's Pizza",        "address": "2602 Columbia Pike, Arlington, VA 22204"},
    "Extreme Pizza":                     {"name": "Extreme Pizza",         "address": "1419 S Fern St, Arlington, VA 22202"},
    "District Pizza Palace":             {"name": "District Pizza Palace", "address": "2325 S Eads St, Arlington, VA 22202"},
}

# A shop is "busy" or a "spike" only when it is both relatively and absolutely above its usual hour,
# so a quiet shop going from 5 to 10 does not read as a 200% surge.
BUSY_RATIO, BUSY_GAP = 150, 20
SPIKE_RATIO, SPIKE_GAP = 200, 30
EXTREME_RATIO, EXTREME_GAP = 250, 40
QUIET_RATIO = 60  # below 60% of the usual hour reads as quieter than usual


def popularity(value):
    """0-100 integer; None for missing, non-numeric or out of range (0 is a valid empty shop)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(round(value)) if 0 <= value <= 100 else None


def load_venues(path=None) -> dict:
    try:
        data = json.loads(Path(path or VENUES_FILE).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def usual_week_from_besttime(week_raw) -> dict | None:
    """
    BestTime week_raw2 → {'0'(Sunday)…'6': 24 slots indexed by local clock hour}.
    BestTime days are Monday=0 and run 6 AM–5 AM, so slots 18–23 belong to the next calendar day.
    """
    usual = {}
    for day in week_raw or []:
        d, raw = (day.get("day_int"), day.get("day_raw")) if isinstance(day, dict) else (None, None)
        if not isinstance(d, int) or isinstance(d, bool) or not 0 <= d <= 6 or not isinstance(raw, list) or len(raw) != 24:
            continue
        sunday_based = (d + 1) % 7
        for i, value in enumerate(raw):
            key = str(sunday_based if i < 18 else (sunday_based + 1) % 7)
            usual.setdefault(key, [None] * 24)[(6 + i) % 24] = popularity(value)
    usual = {k: v for k, v in usual.items() if any(x is not None for x in v)}
    return usual or None


def usual_at(usual_week, when: datetime):
    local = when.astimezone(ET)
    day = (usual_week or {}).get(str((local.weekday() + 1) % 7))
    return day[local.hour] if isinstance(day, list) and len(day) == 24 else None


def shop_status(live, usual):
    """(status, percentage_of_usual, spike_magnitude) for an open shop with a live reading."""
    pct = round(live / usual * 100) if usual else None
    gap = live - usual if usual is not None else None
    if pct is not None and pct >= SPIKE_RATIO and gap >= SPIKE_GAP:
        return "spike", pct, ("EXTREME" if pct >= EXTREME_RATIO and gap >= EXTREME_GAP else "HIGH")
    if pct is not None and pct >= BUSY_RATIO and gap >= BUSY_GAP:
        return "busy", pct, None
    return ("quiet" if pct is not None and pct < QUIET_RATIO else "normal"), pct, None


FEED_MAX_AGE = timedelta(minutes=90)  # a feed live reading older than this is not "now"


def feed_shops(payload) -> dict:
    """Public popular-times feed (main source since 2026-10-29) → {display name: {usual_week, live, recorded_at}}.

    Our own BestTime data only fills what the feed lacks; the page never names the provider.
    Its baseline_popular_times keys are '0'(Sunday)…'6' with {hour, popularity} rows (local hour).
    """
    out = {}
    for src in (payload or {}).get("data") or []:
        if not isinstance(src, dict) or src.get("name") not in PIZZA_VENUES:
            continue
        usual = {}
        for day, rows in (src.get("baseline_popular_times") or {}).items():
            if str(day) not in {"0", "1", "2", "3", "4", "5", "6"} or not isinstance(rows, list):
                continue
            hours = [None] * 24
            for row in rows:
                hour = row.get("hour") if isinstance(row, dict) else None
                if isinstance(hour, int) and not isinstance(hour, bool) and 0 <= hour <= 23:
                    hours[hour] = popularity(row.get("popularity"))
            if any(v is not None for v in hours):
                usual[str(day)] = hours
        out[src["name"]] = {"usual_week": usual or None, "live": popularity(src.get("current_popularity")),
                            "recorded_at": src.get("recorded_at")}
    return out


APIFY_DAYS = ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday"]
COMPASS_DAYS = ["Su", "Mo", "Tu", "We", "Th", "Fr", "Sa"]


def compass_week(histogram) -> dict:
    """compass popularTimesHistogram {'Su': [{'hour': 6, 'occupancyPercent': 0}, …, {'hour': 0…}], …} →
    {'0'(Sunday)…'6': 24 local-time slots}. Google lists a day's late hours after 23 (…, 23, 0, 1, 2):
    those belong to the next calendar day, so they are placed there. Hours Google does not list stay None."""
    if not isinstance(histogram, dict):
        return {}
    slots = {str(d): [None] * 24 for d in range(7)}
    for d, key in enumerate(COMPASS_DAYS):
        rows = histogram.get(key)
        if not isinstance(rows, list):
            continue
        day, prev = d, -1
        for row in rows:
            hour = (row or {}).get("hour") if isinstance(row, dict) else None
            if not isinstance(hour, int) or isinstance(hour, bool) or not 0 <= hour <= 23:
                continue
            if hour < prev:          # wrapped past midnight
                day = (d + 1) % 7
            prev = hour
            slots[str(day)][hour] = popularity(row.get("occupancyPercent"))
    return {k: v for k, v in slots.items() if any(x is not None for x in v)}
# Staff closing up can keep a shop "busy" for a while after its listed closing time. Only a live reading
# this long after closing (or before opening) counts as after-hours activity.
AFTER_HOURS_GRACE = timedelta(minutes=60)


def apify_entries(items, names_by_place_id, now, hours_by_name=None) -> dict:
    """Apify Google Maps items → {display name: feed-style entry}, pizza shops and bars alike.

    compass items carry popularTimesHistogram (see compass_week); older scraperlink items carry
    popularTimes {'Monday': {'6': 0…100, …, '23': …}} in local time; either becomes the usual week
    ({'0'(Sunday)…'6': 24 slots}, hours Google does not list stay None). popularTimesLivePercent is
    Google's live reading for this moment. Outside its stored opening hours a shop is closed unless Google
    still reports a live value above 0: that reading is kept (Google normally reports nothing for a closed
    shop), and more than AFTER_HOURS_GRACE past closing it is flagged after_hours, an anomaly in itself.
    A 0 or missing reading outside opening hours means closed. A venue Google has no popular
    times for (popularTimesStatus 'unavailable') keeps usual_week and live as None, never 0.
    """
    from venue_hours import open_at
    out = {}
    for item in items or []:
        name = names_by_place_id.get((item or {}).get("placeId")) if isinstance(item, dict) else None
        if not name:
            continue
        usual = compass_week(item.get("popularTimesHistogram"))
        for d, day in enumerate([] if usual else APIFY_DAYS):
            row = (item.get("popularTimes") or {}).get(day) if isinstance(item.get("popularTimes"), dict) else None
            if not isinstance(row, dict):
                continue
            slots = [None] * 24
            for hour, value in row.items():
                if str(hour).isdigit() and 0 <= int(hour) <= 23:
                    slots[int(hour)] = popularity(value)
            if any(v is not None for v in slots):
                usual[str(d)] = slots
        hours = ((hours_by_name or {}).get(name) or {}).get("hours")
        is_open = open_at(hours, now)
        live = popularity(item.get("popularTimesLivePercent"))
        after_hours = False
        if is_open is False:
            if live:
                after_hours = open_at(hours, now - AFTER_HOURS_GRACE) is not True
            else:
                live = None
        out[name] = {"usual_week": usual or None, "live": live, "recorded_at": now.isoformat(),
                     "live_text": item.get("popularTimesLiveText") if live is not None else None,
                     "closed": is_open is False and live is None, "source": "apify",
                     **({"past_closing": True} if is_open is False and live is not None else {}),
                     **({"after_hours": True} if after_hours else {})}
    return out


def _feed_live(entry, now):
    """The feed's live value only when it is present and recent; (value, observed_at)."""
    value = (entry or {}).get("live")
    try:
        at = datetime.fromisoformat(str(entry.get("recorded_at")).replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None, None
    if value is None or not at.tzinfo or not (timedelta(0) <= now - at <= FEED_MAX_AGE):
        return None, None
    return value, at.isoformat()


def _recent(points, now, hours=24):
    out = []
    for p in points or []:
        try:
            at = datetime.fromisoformat(str(p.get("at")).replace("Z", "+00:00"))
        except (AttributeError, ValueError):
            continue
        if at.tzinfo and now - timedelta(hours=hours) < at <= now:
            out.append({"at": p["at"], "v": popularity(p.get("v"))})
    return out


def build_shops(live: dict, venues: dict, previous_shops, now: datetime, queried: bool,
                feed: dict | None = None) -> list[dict]:
    """
    live: {display name: besttime_live result} for this run ({} when not queried).
    previous_shops: last data.json pizza list, for the 24-hour history of our own readings.
    queried: False outside the US Eastern 16–24 window, so missing readings are "waiting", not failures.
    feed: feed_shops() output, the main source: its usual week and recent live value come first;
          our own BestTime reading / stored week fill in where the feed has none.
    """
    prev = {s.get("name"): s for s in previous_shops or [] if isinstance(s, dict)}
    shops = []
    for name, venue in PIZZA_VENUES.items():
        stored = (venues.get("venues") or {}).get(name) or {}
        main = (feed or {}).get(name) or {}
        usual_week = main.get("usual_week") or stored.get("usual_week")
        result = live.get(name) or {}
        value, observed = _feed_live(main, now)
        source = main.get("source", "feed") if value is not None else "none"
        if value is None and result.get("live_available"):
            value = popularity(result.get("live_busyness"))
            source, observed = ("besttime", now.isoformat()) if value is not None else ("none", None)
        hourly = _recent((prev.get(name) or {}).get("hourly_24h"), now)
        if value is not None and not any(p.get("at") == observed for p in hourly):
            hourly = (hourly + [{"at": observed, "v": value}])[-24:]
        usual = usual_at(usual_week, now)
        if usual is None:
            usual = popularity(result.get("forecasted"))
        after_hours = bool(main.get("after_hours")) and value is not None and source == main.get("source")
        if value is not None:
            status, pct, magnitude = shop_status(value, usual)
            if after_hours and status not in ("spike", "busy"):
                status = "after_hours"  # busy past its listed closing time: unusual whatever the usual level
            is_open = True
        else:
            pct = magnitude = None
            closed = result.get("open") in (False, "Closed", "closed") or main.get("closed") is True
            is_open = False if closed else None
            status = ("closed" if closed else "baseline_only" if not stored.get("venue_id") and usual_week
                      else "setup_needed" if not stored.get("venue_id")
                      else "waiting" if not queried else "unavailable")
        shops.append({
            "name": name,
            "busyness": value,
            "is_open": is_open,
            "status": status,
            "usual_now": usual,
            "percentage_of_usual": pct,
            "spike": status == "spike",
            "spike_magnitude": magnitude,
            "hourly_24h": hourly,
            "usual_week": usual_week,
            "address": venue["address"],
            "data_source": source,
            **({"after_hours": True} if after_hours else {}),
            **({"live_text": main["live_text"]} if value is not None and main.get("live_text") else {}),
            "recorded_at": observed,
            **({"error_message": result["error_message"]} if result.get("error_message") else {}),
        })
    return shops


# Time of the reading decides how much an above-usual shop counts. Meal rushes are busy anyway and
# noisy; late night is normally quiet, so a crowd there means more. (ET clock hour of the reading.)
MEAL_HOURS = set(range(11, 14)) | set(range(17, 20))
LATE_HOURS = {22, 23, 0, 1, 2, 3, 4}
WINDOW_WEIGHT = {"meal": 0.5, "evening": 1.0, "late": 1.5}


def reading_window(when: datetime | None) -> str | None:
    """'meal' | 'late' | 'evening' (any other hour) for the ET hour of a reading; None without a time."""
    if when is None:
        return None
    hour = when.astimezone(ET).hour
    return "meal" if hour in MEAL_HOURS else "late" if hour in LATE_HOURS else "evening"


def _parse_at(value):
    try:
        at = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    return at if at.tzinfo else None


def summarize(shops: list[dict], venues: dict, queried: bool, now: datetime) -> dict:
    """Block-level reading and the WPI pizza factor (None unless at least two shops can be compared).

    One shop alone is at most "busy": a single crowded shop can be a party or a promotion. "spike" needs
    at least two shops clearly above their usual hour; during a meal rush two real spikes or three busy shops.
    The index weighs each shop's excess by the time of its reading (WINDOW_WEIGHT).
    """
    live = [s for s in shops if s.get("busyness") is not None]
    compared = [s for s in live if s.get("percentage_of_usual") is not None]
    busy = [s for s in live if s["status"] in ("busy", "after_hours")]
    spikes = [s for s in live if s["status"] == "spike"]
    ready = sum(1 for v in (venues.get("venues") or {}).values() if isinstance(v, dict) and v.get("venue_id"))
    if live:
        state = "ok"
    elif not ready:
        state = "baseline_only" if any(s.get("usual_week") for s in shops) else "setup_needed"
    elif not queried:
        state = "off_hours"
    else:
        state = "no_live"
    queried_at = (max((s["recorded_at"] for s in live if s.get("recorded_at")), default=None) if live
                  else now.isoformat() if queried else None)
    window = reading_window(_parse_at(queried_at) or now) if live else None
    hot = len(busy) + len(spikes)
    level = None
    if live:
        # Meal rush: two real spikes, or three or more shops busy at once (the 2025-06-12 7 PM case was
        # "almost every shop"); elsewhere any two shops above usual.
        enough = (len(spikes) >= 2 or hot >= 3) if window == "meal" else hot >= 2
        level = "spike" if enough else "busy" if hot else "normal"
    index = None
    if len(compared) >= 2:
        def weight(s):
            return WINDOW_WEIGHT.get(reading_window(_parse_at(s.get("recorded_at")) or now), 1.0)
        index = round(min(100.0, sum(max(0, s["percentage_of_usual"] - 100) * weight(s) for s in compared)
                          / len(compared)), 1)
    return {
        "state": state, "level": level, "index": index, "window": window, "hot_count": hot,
        "context": busy_context(_parse_at(queried_at) or now) if live else None,
        "thin": 0 < len(live) < THIN_LIVE,
        "live_count": len(live), "total": len(shops), "ready_venues": ready,
        "busy": [s["name"] for s in busy], "spikes": [s["name"] for s in spikes],
        "after_hours": [s["name"] for s in live if s.get("after_hours")],
        "queried_at": queried_at,
    }


THIN_LIVE = 3          # fewer shops with a live value than this: too few to call the block "normal"
CONFIRM_GAP = timedelta(hours=3)   # the earlier rush reading must be this recent to confirm a new one


def _nth_weekday(year, month, weekday, n):
    """Date of the n-th weekday (Mon=0) of a month; n=-1 is the last one."""
    from datetime import date
    if n > 0:
        first = date(year, month, 1)
        return first + timedelta(days=(weekday - first.weekday()) % 7 + 7 * (n - 1))
    last = (date(year + (month == 12), month % 12 + 1, 1) - timedelta(days=1))
    return last - timedelta(days=(last.weekday() - weekday) % 7)


def us_federal_holiday(day) -> bool:
    """US federal holidays (observed dates not shifted; only for a 'usually busy' note)."""
    y = day.year
    fixed = {(1, 1), (6, 19), (7, 4), (11, 11), (12, 25)}
    if (day.month, day.day) in fixed:
        return True
    return day in {_nth_weekday(y, 1, 0, 3), _nth_weekday(y, 2, 0, 3), _nth_weekday(y, 5, 0, -1),
                   _nth_weekday(y, 9, 0, 1), _nth_weekday(y, 10, 0, 2), _nth_weekday(y, 11, 3, 4)}


def busy_context(when: datetime | None) -> str | None:
    """'holiday' | 'weekend' | 'friday_night' when shops are usually busier anyway (ET date of the reading)."""
    if when is None:
        return None
    local = when.astimezone(ET)
    if us_federal_holiday(local.date()):
        return "holiday"
    if local.weekday() >= 5:
        return "weekend"
    if local.weekday() == 4 and local.hour >= 17:
        return "friday_night"
    return None


def confirm_level(summary: dict, previous: dict | None) -> dict:
    """A block-wide rush shows only when two query rounds in a row read as one (as the Telegram alert does).

    summary["level"] from summarize() is this round's reading; it moves to raw_level, and level becomes "busy"
    with confirming=True until the previous round (at most CONFIRM_GAP earlier) was also a rush. A rebuild of
    the same round (same queried_at, e.g. the full update after a pizza-only run) keeps that round's decision.
    """
    out = dict(summary)
    raw = out["raw_level"] = summary.get("level")
    prev = previous if isinstance(previous, dict) else {}
    same = prev.get("queried_at") and prev.get("queried_at") == summary.get("queried_at")
    prev_raw = prev.get("prev_raw_level") if same else prev.get("raw_level", prev.get("level"))
    prev_at = _parse_at(prev.get("prev_queried_at") if same else prev.get("queried_at"))
    out["prev_raw_level"] = prev_raw
    out["prev_queried_at"] = prev_at.isoformat() if prev_at else None
    if raw != "spike":
        return out
    now_at = _parse_at(summary.get("queried_at"))
    confirmed = (prev_raw == "spike" and prev_at is not None and now_at is not None
                 and timedelta(0) < now_at - prev_at <= CONFIRM_GAP)
    if not confirmed:
        out["level"], out["confirming"] = "busy", True
    return out


LOG_LIMIT = 60   # newest busy/rush rounds kept in data.json pizza_log


def update_log(log, summary: dict, shops: list[dict]) -> list[dict]:
    """Append this round to the anomaly log when it read busy or rush (raw_level), keyed by queried_at.

    A rebuild of the same round replaces its entry; quiet rounds add nothing. Each entry keeps the original
    reading time, the shown level, the round's own level and the shops above usual. "review" stays None until
    someone checks the news afterwards (the site never fills it in by itself).
    """
    out = [e for e in (log or []) if isinstance(e, dict) and e.get("at")]
    raw = summary.get("raw_level", summary.get("level"))
    at = summary.get("queried_at")
    if raw not in ("busy", "spike") or not at:
        return out[-LOG_LIMIT:]
    hot = [{"name": s["name"], "busyness": s.get("busyness"), "pct": s.get("percentage_of_usual"),
            "status": s.get("status")}
           for s in shops if s.get("busyness") is not None and s.get("status") in ("busy", "spike", "after_hours")]
    old = next((e for e in out if e["at"] == at), {})
    entry = {"at": at, "level": summary.get("level"), "raw_level": raw, "index": summary.get("index"),
             "window": summary.get("window"), "context": summary.get("context"),
             "live": summary.get("live_count"), "shops": hot, "review": old.get("review")}
    out = [e for e in out if e["at"] != at] + [entry]
    out.sort(key=lambda e: str(e["at"]))
    return out[-LOG_LIMIT:]


def spike_events(shops: list[dict]) -> list[dict]:
    return [{"place_name": s["name"], "spike_magnitude": s["spike_magnitude"],
             "percentage_of_usual": s["percentage_of_usual"], "at": s["recorded_at"], "minutes_ago": 0}
            for s in shops if s.get("status") == "spike"]
