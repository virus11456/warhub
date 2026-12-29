"""One-off: fill a newly added region's count into the stored 48-hour GDELT events series.

Run after adding a region to gdelt_event_intensity.REGION_RULES and ADDED_REGIONS, so it does not wait a day
for a baseline. Each stored window is recomputed from the same public export files; the new count is written
only when the total and every already stored region count reproduce exactly. Otherwise the sample stays
unknown for that region (never zero). Observation times and existing numbers are not changed.

    python scripts/backfill_gdelt_region.py cuba [--base URL] [--write]
"""
import argparse
import json
import sys
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from gdelt_event_intensity import REGION_RULES, count_articles, regional_metrics, rule_version
from probe_gdelt_events import rows_from_archive

DATA_FILE = Path(__file__).resolve().parents[1] / 'data' / 'data.json'
MIRROR = 'https://storage.googleapis.com/data.gdeltproject.org/gdeltv2/'


def stamps(row):
    at, end = datetime.fromisoformat(row['window_start']) + timedelta(minutes=15), datetime.fromisoformat(row['window_end'])
    out = []
    while at <= end:
        out.append(at.strftime('%Y%m%d%H%M%S'))
        at += timedelta(minutes=15)
    return out


def backfill(series, key, load):
    """Return (new series, filled, skipped); `load(stamp)` gives the parsed rows of one export file."""
    out, filled, skipped = [], 0, 0
    for row in series:
        if key in row['region_articles']:
            out.append(row)
            continue
        try:
            counts = count_articles([load(stamp) for stamp in stamps(row)])
        except Exception as exc:
            print(row['window_end'], 'skipped:', type(exc).__name__)
            counts = None
        if counts and counts['total_articles'] == row['total_articles'] and all(
                counts['region_articles'].get(k) == v for k, v in row['region_articles'].items()):
            row = {**row, 'region_articles': {**row['region_articles'], key: counts['region_articles'][key]},
                   'rule_versions': {**(row.get('rule_versions') or {}), key: rule_version(key)}}
            filled += 1
        else:
            skipped += 1
        out.append(row)
    return out, filled, skipped


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('region', choices=sorted(REGION_RULES))
    parser.add_argument('--base', default=MIRROR)
    parser.add_argument('--write', action='store_true')
    args = parser.parse_args()
    data = json.loads(DATA_FILE.read_text(encoding='utf-8'))
    events = data['gdelt_events']
    wanted = sorted({s for r in events['series'] if args.region not in r['region_articles'] for s in stamps(r)})

    def fetch(stamp):
        try:
            with urllib.request.urlopen(f'{args.base}{stamp}.export.CSV.zip', timeout=20) as response:
                return stamp, rows_from_archive(response.read(), f'{stamp}.export.CSV', 61)
        except Exception as exc:
            return stamp, exc

    with ThreadPoolExecutor(8) as pool:
        files = dict(pool.map(fetch, wanted))

    def load(stamp):
        if isinstance(files[stamp], Exception):
            raise files[stamp]
        return files[stamp]

    series, filled, skipped = backfill(events['series'], args.region, load)
    for row in series:
        print(row['window_end'], row['region_articles'].get(args.region), '/', row['total_articles'])
    print(f'filled={filled} skipped={skipped}')
    now = datetime.fromisoformat(data['updated_at'])
    print(regional_metrics(series, now, fresh=True)[args.region])
    if args.write and filled:
        events['series'] = series
        DATA_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')


if __name__ == '__main__':
    main()
