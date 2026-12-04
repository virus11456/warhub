"""One-off probe: can an Apify Google Maps actor return live busyness for our 10 venues?

Run by hand (.github/workflows/apify-probe.yml). Reads APIFY_TOKEN, looks the stored Google place IDs
(data/venue_hours.json) up with one actor, and prints per venue whether usual (weekly) popular times
and a live value came back. Writes nothing to the repository and never prints the token.
Cost on Apify's free tier for 10 venues: scraperlink ≈ $0.008, coregent ≈ $0.03, compass ≈ $0.06.
"""
import argparse
import json
import os
import sys
import urllib.error
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
ACTORS = {
    "scraperlink": ("scraperlink~google-maps-scraper",
                    lambda ids: {"placeIds": ids, "popularTimes": True, "placeDetails": False, "maxReviews": 0,
                                 "maxImages": 0, "hl": "en"}),
    "coregent": ("coregent~google-maps-popular-times-scraper",
                 lambda ids: {"placeIds": ids, "includePopularTimes": True, "includeLiveBusyness": True,
                              "includePlaceDetails": False}),
    "compass": ("compass~crawler-google-places",
                lambda ids: {"placeIds": ids, "scrapePlaceDetailPage": True, "maxReviews": 0, "maxImages": 0,
                             "language": "en"}),
}
LIVE_KEYS = ("livepercent", "livetext", "live_", "current", "now")  # not "live": it matches "deLIVEry"


def venues():
    data = json.loads((ROOT / "data" / "venue_hours.json").read_text(encoding="utf-8"))
    return {v["place_id"]: (name, v.get("kind")) for name, v in (data.get("venues") or {}).items()
            if v.get("place_id") and not v.get("permanently_closed")}


def run(actor, payload, token, timeout):
    url = f"https://api.apify.com/v2/acts/{actor}/run-sync-get-dataset-items?timeout={timeout}"
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout + 30) as resp:
        return json.loads(resp.read())


def last_run(actor, token, lines):
    """Print the account's most recent run of this actor (status, message, input, log tail). Starts no run, costs nothing."""
    def get(path, raw=False):
        req = urllib.request.Request(f"https://api.apify.com/v2/{path}", headers={"Authorization": f"Bearer {token}"})
        with urllib.request.urlopen(req, timeout=60) as resp:
            body = resp.read().decode(errors="replace")
        return body if raw else json.loads(body)
    run_ = get(f"acts/{actor}/runs/last").get("data") or {}
    print("LAST RUN", json.dumps({k: run_.get(k) for k in ("id", "status", "statusMessage", "startedAt", "finishedAt",
                                                           "buildNumber", "exitCode")}, ensure_ascii=False))
    print("STATS", json.dumps({k: (run_.get("stats") or {}).get(k) for k in ("runTimeSecs", "computeUnits")}),
          "USAGE_USD", run_.get("usageTotalUsd"))
    store = run_.get("defaultKeyValueStoreId")
    if store:
        try:
            print("INPUT", get(f"key-value-stores/{store}/records/INPUT", raw=True)[:800].replace(token, "***"))
        except urllib.error.HTTPError as e:
            print("INPUT unavailable", e.code)
    if run_.get("id"):
        log = get(f"actor-runs/{run_['id']}/log", raw=True).replace(token, "***").splitlines()
        print(f"LOG (last {lines} of {len(log)} lines)")
        for line in log[-lines:]:
            print("   ", line[:300])


def popular_fields(item, prefix=""):
    """Flatten keys that look like popular-times / busyness data, with short value previews."""
    out = {}
    for k, v in (item.items() if isinstance(item, dict) else []):
        key = f"{prefix}{k}"
        if any(w in k.lower() for w in ("popular", "busy", "live", "occupancy", "crowd")):
            out[key] = v if isinstance(v, (int, float, str, bool)) or v is None else f"<{type(v).__name__} len={len(v)}>"
        if isinstance(v, dict) and len(prefix) < 40:
            out.update(popular_fields(v, key + "."))
    return out


HOURS_WORDS = ("hour", "open", "closed", "business_status", "permanent", "temporar")


def hours_fields(item, prefix=""):
    """Keys that look like opening hours / business status, values shown in full (short JSON)."""
    out = {}
    for k, v in (item.items() if isinstance(item, dict) else []):
        key = f"{prefix}{k}"
        if any(w in k.lower() for w in HOURS_WORDS) and "popular" not in k.lower():
            out[key] = json.dumps(v, ensure_ascii=False)[:400]
        elif isinstance(v, dict) and len(prefix) < 40:
            out.update(hours_fields(v, key + "."))
    return out


def stored_hours():
    data = json.loads((ROOT / "data" / "venue_hours.json").read_text(encoding="utf-8"))
    return {v.get("place_id"): (name, v.get("hours")) for name, v in (data.get("venues") or {}).items()}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("actor", choices=sorted(ACTORS))
    ap.add_argument("--timeout", type=int, default=240)
    ap.add_argument("--raw", action="store_true", help="also print the first item's popular-times fields in full")
    ap.add_argument("--hours", action="store_true", help="request place details and print opening-hours fields "
                    "next to the hours stored from SerpApi (data/venue_hours.json)")
    ap.add_argument("--last-log", action="store_true", help="only print the most recent run of this actor "
                    "(status, input, log tail); starts no new run")
    args = ap.parse_args()
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if not token:
        sys.exit("APIFY_TOKEN is not set (GitHub → Settings → Secrets and variables → Actions)")
    places = venues()
    actor, build = ACTORS[args.actor]
    if args.last_log:
        try:
            last_run(actor, token, 120)
        except urllib.error.HTTPError as e:
            sys.exit(f"HTTP {e.code}: {e.read().decode(errors='replace')[:300].replace(token, '***')}")
        return
    print(f"actor {actor}: {len(places)} venues")
    payload = build(list(places))
    if args.hours:
        payload.update(placeDetails=True) if args.actor == "scraperlink" else payload.update(scrapePlaceDetailPage=True)
    try:
        items = run(actor, payload, token, args.timeout)
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")[:300].replace(token, "***")
        sys.exit(f"HTTP {e.code}: {body}")
    print(f"{len(items)} items returned")
    live_count = usual_count = 0
    for item in items:
        pid = item.get("placeId") or item.get("place_id") or item.get("placeID") or ""
        name, kind = places.get(pid, (item.get("title") or item.get("name") or "?", "?"))
        fields = popular_fields(item)
        has_live = any(any(w in k.lower() for w in LIVE_KEYS) and v not in (None, "", 0, False) for k, v in fields.items())
        has_usual = any(("histogram" in k.lower() or "popular" in k.lower()) and str(v).startswith("<") for k, v in fields.items())
        live_count += has_live
        usual_count += has_usual
        print(f"\n[{kind}] {name}  usual={'yes' if has_usual else 'no'}  live={'yes' if has_live else 'no'}")
        for k, v in sorted(fields.items()):
            print(f"    {k}: {v}")
    if args.hours:
        stored = stored_hours()
        got = 0
        for item in items:
            pid = item.get("placeId") or item.get("place_id") or ""
            name, saved = stored.get(pid, (item.get("title") or "?", None))
            fields = hours_fields(item)
            got += bool(fields)
            print(f"\nHOURS {name}: {len(fields)} field(s)")
            for k, v in sorted(fields.items()):
                print(f"    {k}: {v}")
            print(f"    stored (SerpApi): {json.dumps(saved, ensure_ascii=False)[:300]}")
        print(f"\nHOURS SUMMARY: hours-like fields for {got}/{len(items)} items")
        if items:
            print("ALL KEYS (first item):", sorted(items[0].keys()))
    if args.raw and items:
        first = next((i for i in items if i.get("popularTimes")), items[0])
        print("\nRAW", json.dumps({k: v for k, v in first.items() if "popular" in k.lower() or k in ("placeId", "title", "openingHours", "timezone")}, ensure_ascii=False)[:6000])
    print(f"\nSUMMARY {args.actor}: usual {usual_count}/{len(places)}, live {live_count}/{len(places)}")


if __name__ == "__main__":
    main()
