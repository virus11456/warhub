"""Regional conflict-coverage share from GDELT 2.0 Events export files.

Fallback for the DOC timelinevol factor when that API is rate limited. It is a
different measurement (event articles, not DOC full-text matches), so it is
stored separately, labelled as such, and only scored against its own baseline.
"""
import math
import re
from datetime import datetime, timedelta, timezone

BATCHES = 8                 # 2 hours of 15-minute export files per collection
BATCH_EXTRA = 4             # older batches tried when the newest are not yet downloadable
BASELINE_HOURS = 48
MIN_BASELINE_SAMPLES = 12
MIN_BASELINE_SPAN_HOURS = 24
MIN_BASELINE_REGION_ARTICLES = 30
# Pseudo-count added to both sides of the ratio. Low-volume regions (South China Sea, Korea:
# often 0-30 articles a window) otherwise swing to 0 or 100 on noise; large regions barely move.
SMOOTHING_ARTICLES = 20
STALE_HOURS = 6
CONFLICT_QUAD_CLASSES = {'3', '4'}   # verbal / material conflict

# Columns from the GDELT 2.0 Event codebook (61 columns).
ID, ACTOR1_COUNTRY, ACTOR2_COUNTRY, QUAD_CLASS, NUM_ARTICLES = 0, 7, 17, 29, 33
ACTION_GEO_NAME, ACTION_GEO_COUNTRY = 52, 53

# Actors use CAMEO country codes; ActionGeo uses FIPS 10-4 country codes.
REGION_RULES = {
    'ukraine': {'actors': {'UKR', 'RUS'}, 'geo': {'UP', 'RS'}},
    # Yemen and Saudi Arabia added 2026-12-01 (Houthi–Saudi front of the Iran war).
    'mideast': {'actors': {'IRN', 'ISR', 'YEM', 'SAU'}, 'geo': {'IR', 'IS', 'YM', 'SA'}},
    'taiwan': {'actors': {'TWN'}, 'geo': {'TW'}},
    'korea': {'actors': {'PRK'}, 'geo': {'KN'}},
    'southsea': {'actors': set(), 'geo': set(),
                 'place': re.compile(r'south china sea|spratly|scarborough|paracel|second thomas shoal', re.I),
                 'pairs': ({'CHN', 'PHL'}, {'CHN', 'VNM'})},
    'cuba': {'actors': {'CUB'}, 'geo': {'CU'}},
}
# Regions added after samples were already being kept. A sample from before the region existed has no count
# for it: unknown, not zero, and still valid for every other region (their baselines must survive).
ADDED_REGIONS = {'cuba'}


# Bumped when a region's rule widens or narrows. Samples counted under another version measure a different
# set of events, so they are never that region's baseline; the region re-accumulates (about a day) instead
# of showing a jump that only reflects the wider definition. Samples without a version are version 1.
RULE_VERSIONS = {'mideast': 2}
# The rule each widened region used before (version - 1). Until the widened rule has its own baseline, the
# region keeps being scored under this previous rule so it never drops out of the ranking (no gap, no jump).
PREVIOUS_RULES = {'mideast': {'actors': {'IRN', 'ISR'}, 'geo': {'IR', 'IS'}}}


def rule_version(key):
    return RULE_VERSIONS.get(key, 1)


def _sample_version(row, key):
    versions = row.get('rule_versions')
    value = versions.get(key) if isinstance(versions, dict) else None
    return value if isinstance(value, int) and not isinstance(value, bool) else 1


def batch_stamps(latest, count=BATCHES):
    end = datetime.strptime(latest, '%Y%m%d%H%M%S').replace(tzinfo=timezone.utc)
    if end.minute % 15 or end.second:
        raise ValueError('invalid_batch_stamp')
    return [(end - timedelta(minutes=15 * i)).strftime('%Y%m%d%H%M%S') for i in range(count)][::-1]


def _in_region(row, rule):
    actors = {row[ACTOR1_COUNTRY], row[ACTOR2_COUNTRY]}
    if actors & rule['actors'] or row[ACTION_GEO_COUNTRY] in rule['geo']:
        return True
    if rule.get('place') and rule['place'].search(row[ACTION_GEO_NAME]):
        return True
    return any(pair <= actors for pair in rule.get('pairs', ()))


def count_articles(batches):
    """Article totals for one window; each GlobalEventID counts once."""
    seen, total = set(), 0
    regions = dict.fromkeys(REGION_RULES, 0)
    previous = dict.fromkeys(PREVIOUS_RULES, 0)
    for rows in batches:
        for row in rows:
            if row[ID] in seen:
                continue
            seen.add(row[ID])
            try:
                articles = int(row[NUM_ARTICLES])
            except ValueError:
                raise ValueError('invalid_article_count') from None
            if articles < 0:
                raise ValueError('invalid_article_count')
            total += articles
            if row[QUAD_CLASS] in CONFLICT_QUAD_CLASSES:
                for key, rule in REGION_RULES.items():
                    if _in_region(row, rule):
                        regions[key] += articles
                for key, rule in PREVIOUS_RULES.items():
                    if _in_region(row, rule):
                        previous[key] += articles
    if total <= 0:
        raise ValueError('empty_window')
    return {'total_articles': total, 'event_count': len(seen), 'region_articles': regions,
            'region_articles_previous': previous}


def sample(counts, window_start, window_end):
    return {'window_start': window_start.isoformat(), 'window_end': window_end.isoformat(),
            'total_articles': counts['total_articles'],
            'region_articles': dict(counts['region_articles']),
            'region_articles_previous': dict(counts.get('region_articles_previous') or {}),
            'rule_versions': {key: rule_version(key) for key in REGION_RULES}}


def _valid_sample(row):
    try:
        end = datetime.fromisoformat(row['window_end'])
        total = row['total_articles']
        regions = row['region_articles']
        ok = (end.tzinfo is not None and isinstance(total, int) and not isinstance(total, bool) and total > 0
              and isinstance(regions, dict)
              and all((k in ADDED_REGIONS and k not in regions)
                      or (isinstance(regions.get(k), int) and not isinstance(regions.get(k), bool)
                          and 0 <= regions[k] <= total) for k in REGION_RULES))
        return end if ok else None
    except (KeyError, TypeError, ValueError):
        return None


def update_series(previous, new, now):
    """Keep valid samples from the last 48h; a repeated window end is replaced, not duplicated."""
    rows = {}
    for row in list(previous or []) + ([new] if new else []):
        end = _valid_sample(row)
        if end and now - timedelta(hours=BASELINE_HOURS + 2) <= end <= now + timedelta(minutes=15):
            rows[end] = row
    return [rows[k] for k in sorted(rows)]


def _previous_count(row, key, current):
    """This sample's count under the rule before `current`: the stored count for samples of that version,
    or the parallel count newer samples keep; None when unknown."""
    if key not in PREVIOUS_RULES:
        return None
    if _sample_version(row, key) == current - 1:
        return row['region_articles'][key]
    value = (row.get('region_articles_previous') or {}).get(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and 0 <= value <= row['total_articles'] else None


def _baseline_ready(baseline, latest_end):
    span = (latest_end - baseline[0][0]).total_seconds() / 3600 if baseline else 0
    return len(baseline) >= MIN_BASELINE_SAMPLES and span >= MIN_BASELINE_SPAN_HOURS


def _score_row(key, latest, observed, baseline, latest_end, stale):
    """One region's share, baseline and score from (window_end, region articles, total articles) rows."""
    share = observed / latest['total_articles'] * 100
    row = {'provider': 'gdelt_events', 'metric': 'conflict_event_article_share',
           'observed_at': latest['window_end'], 'window_start': latest['window_start'],
           'latest': round(share, 3), 'region_articles': observed,
           'total_articles': latest['total_articles'], 'baseline_samples': len(baseline),
           'stale': stale, 'score': None, 'avg48h': None, 'delta_pct': None}
    region_sum = sum(c for _, c, _ in baseline)
    if not _baseline_ready(baseline, latest_end):
        row['reason'] = 'baseline_accumulating'
    elif region_sum < MIN_BASELINE_REGION_ARTICLES:
        row['reason'] = 'baseline_too_sparse'
    else:
        avg = sum(c / t * 100 for _, c, t in baseline) / len(baseline)
        row['avg48h'] = round(avg, 3)
        if avg > 0:
            row['delta_pct'] = round((share - avg) / avg * 100, 1)
            # Baseline level = 50, double the usual volume = 100, smoothed so a handful of
            # articles cannot max out or zero a sparse region. A measured zero still scores low, not missing.
            expected = avg / 100 * latest['total_articles']
            score = min(100.0, 50 * (observed + SMOOTHING_ARTICLES) / (expected + SMOOTHING_ARTICLES))
            row['score'] = round(score, 1) if math.isfinite(score) else None
        else:
            row['reason'] = 'baseline_too_sparse'
    if stale:
        row['reason'] = row.get('reason') or 'stale_observation'
    return row


def regional_metrics(series, now, fresh):
    """Per-region share and baseline. Missing or sparse baselines stay unscored, never zero."""
    valid = [(e, r) for r in series for e in [_valid_sample(r)] if e]
    out = {}
    if not valid:
        return {key: {'provider': 'gdelt_events', 'stale': True, 'score': None, 'reason': 'no_observation'}
                for key in REGION_RULES}
    latest_end, latest = valid[-1]
    stale = not fresh or now - latest_end > timedelta(hours=STALE_HOURS)
    window = [(e, r) for e, r in valid[:-1] if latest_end - e <= timedelta(hours=BASELINE_HOURS)]
    for key in REGION_RULES:
        if key not in latest['region_articles']:
            out[key] = {'provider': 'gdelt_events', 'stale': stale, 'score': None, 'reason': 'no_observation'}
            continue
        current = _sample_version(latest, key)
        baseline = [(e, r['region_articles'][key], r['total_articles']) for e, r in window
                    if _sample_version(r, key) == current and key in r['region_articles']]
        observed, definition = latest['region_articles'][key], 'current'
        prior = _previous_count(latest, key, current)
        if not _baseline_ready(baseline, latest_end) and prior is not None:
            # The widened rule is still accumulating: score the previous rule against its own history.
            older = [(e, c, r['total_articles']) for e, r in window
                     for c in [_previous_count(r, key, current)] if c is not None]
            if _baseline_ready(older, latest_end):
                baseline, observed, definition = older, prior, 'previous'
        row = _score_row(key, latest, observed, baseline, latest_end, stale)
        if definition == 'previous':
            row['definition'] = 'previous_rule'
        out[key] = row
    return out
