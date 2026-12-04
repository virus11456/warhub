"""Google Maps opening hours for the Pentagon-area pizza shops and bars.

Since 2026-12-01 the hours come from the same Apify run that reads popular times (saved about once a
month, see fetch_data.fetch_popular_times); SerpApi is no longer used. Since 2026-12-04 that run (compass
actor) covers only the 6 pizza shops, so the 4 bars keep their last stored hours.
The page decides "open now" from these hours in Washington time, and the collector skips the paid
Apify run while every venue is closed.

data/venue_hours.json:
  fetched_at: when the hours were last refreshed; source: where they came from
  venues: display name → kind, Google title/address/place_id, hours {'0'(Sunday)…'6': [[start, end] minutes]},
          raw (Google's text per weekday); end > 1440 means the shift runs past midnight;
          permanently_closed / temporarily_closed when Google says so
  errors: display name → why the last refresh could not read that venue (its previous hours are kept)
"""
import json
import re
from datetime import datetime, timezone
from pathlib import Path

HOURS_FILE = Path(__file__).resolve().parent.parent / "data" / "venue_hours.json"
DAYS = ["sunday", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday"]
_TIME = re.compile(r"(\d{1,2})(?::(\d{2}))?\s*(AM|PM)?", re.I)


def parse_range(text):
    """'11 AM–2 PM, 5–10 PM' → [[660, 840], [1020, 1320]]; 'Closed' → []; None when unreadable."""
    t = (text or "").replace(" ", " ").replace(" ", " ").strip()
    if not t:
        return None
    if re.fullmatch(r"closed", t, re.I):
        return []
    if re.search(r"open 24 hours", t, re.I):
        return [[0, 1440]]
    ranges = []
    for part in t.split(","):
        ends = re.split(r"\s*(?:[–—-]|\bto\b)\s*", part.strip())
        if len(ends) != 2:
            return None
        a, b = _TIME.fullmatch(ends[0].strip()), _TIME.fullmatch(ends[1].strip())
        if not a or not b or not b.group(3):
            return None
        def minutes(m, meridiem):
            h, mm = int(m.group(1)), int(m.group(2) or 0)
            if h > 12 or mm > 59:
                raise ValueError
            return (h % 12 + (12 if meridiem.upper() == "PM" else 0)) * 60 + mm
        try:
            end = minutes(b, b.group(3))
            start = minutes(a, a.group(3) or b.group(3))  # Google drops the first AM/PM when both match
        except ValueError:
            return None
        if end <= start:
            end += 1440  # closes after midnight
        ranges.append([start, end])
    return ranges


def parse_hours(rows):
    """Google hours ([{'monday': '…'}, …] or {'Monday': '…'}) → {'0'…'6': ranges}; None if a day is unreadable or missing."""
    days = {}
    for row in ([rows] if isinstance(rows, dict) else rows or []):
        if not isinstance(row, dict):
            continue
        for day, text in row.items():
            if day.lower() in DAYS:
                parsed = parse_range(text)
                if parsed is None:
                    return None
                days[str(DAYS.index(day.lower()))] = parsed
    return days if len(days) == 7 else None


def open_at(hours, when):
    """True/False from stored hours ({'0'(Sunday)…'6': [[start, end] minutes]}, end > 1440 past midnight)
    at an aware datetime; None when the hours are missing or malformed."""
    from zoneinfo import ZoneInfo
    if not isinstance(hours, dict) or len(hours) != 7:
        return None
    local = when.astimezone(ZoneInfo("America/New_York"))
    day, minute = (local.weekday() + 1) % 7, local.hour * 60 + local.minute
    try:
        today = hours[str(day)]
        yesterday = hours[str((day + 6) % 7)]
        if any(a <= minute < b for a, b in today) or any(b > 1440 and minute < b - 1440 for a, b in yesterday):
            return True
    except (KeyError, TypeError, ValueError):
        return None
    return False


def load(path=None):
    try:
        data = json.loads(Path(path or HOURS_FILE).read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def all_closed(store, when):
    """True only when every stored, not permanently closed venue is known to be closed at `when`.
    A venue with missing or unreadable hours counts as possibly open, so the run is not skipped."""
    venues = [v for v in (store.get("venues") or {}).values() if isinstance(v, dict) and not v.get("permanently_closed")]
    return bool(venues) and all(open_at(v.get("hours"), when) is False for v in venues)


def apply_apify_hours(store, items, names_by_place_id, now):
    """Update stored hours from Apify place details (openingHours {'Monday': '10 AM–12 AM', …} or compass
    [{'day': 'Monday', 'hours': '11 AM to 10 PM'}, …], permanentlyClosed, temporarilyClosed). A venue Apify did not return, or whose hours cannot be read,
    keeps its previous hours and gets an error note; nothing is guessed."""
    venues = store.setdefault("venues", {})
    errors, seen = {}, set()
    for item in items or []:
        if not isinstance(item, dict):
            continue
        name = names_by_place_id.get(item.get("placeId") or item.get("place_id"))
        if not name:
            continue
        seen.add(name)
        entry = dict(venues.get(name) or {})
        if item.get("permanentlyClosed") is True:
            entry.update(permanently_closed=True, hours={str(d): [] for d in range(7)}, raw={})
        else:
            rows = item.get("openingHours")
            if isinstance(rows, list) and rows and all(isinstance(r, dict) and "day" in r for r in rows):
                rows = {str(r.get("day")): r.get("hours") for r in rows}
            hours = parse_hours({str(k).lower(): v for k, v in rows.items()} if isinstance(rows, dict) else rows)
            if hours is None:
                errors[name] = "opening hours missing or unreadable"
                continue
            entry.update(hours=hours, raw=rows if isinstance(rows, dict) else {})
            entry.pop("permanently_closed", None)
            if item.get("temporarilyClosed") is True:
                entry["temporarily_closed"] = True
            else:
                entry.pop("temporarily_closed", None)
        venues[name] = entry
    for name in set(names_by_place_id.values()) - seen:
        errors[name] = "not returned by Apify"
    store.update(fetched_at=now.isoformat(), source="Google Maps via Apify", errors=errors)
    return store


def save(store, path=None):
    Path(path or HOURS_FILE).write_text(json.dumps(store, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
