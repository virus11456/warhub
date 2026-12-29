"""Owner reminders about the hand-kept region list. Never scored, never shown on the site.

`candidates`: a country outside REGIONS that has many war-related prediction markets (consider adding it).
`retire`: a listed region whose score stayed low and whose markets have dried up (consider removing it).
Both are suggestions for the owner; nothing is added or removed automatically.
"""
import re
from datetime import datetime, timedelta, timezone

MIN_MARKETS = 5             # distinct war questions about one country
MIN_VOLUME = 250_000        # USD across them; a handful of thin questions is not a signal

SERIES_DAYS = 30
RETIRE_DAYS = 14
RETIRE_MAX_SCORE = 25       # never left the lowest level
RETIRE_MIN_POINTS = 40      # scored runs in the window
RETIRE_MIN_PEAK = 4         # a region that never had markets (Korea: 1) has nothing to dry up
RETIRE_DROP = 0.5           # last-7-day mean at most half of the earlier peak

# Countries not covered by a region. US and China are left out: they are a party in most questions.
COUNTRIES = {
    '委內瑞拉': r'venezuela\w*|caracas|maduro', '墨西哥': r'mexic\w*', '哥倫比亞': r'colombia\w*', '巴拿馬': r'panama\w*',
    '格陵蘭／丹麥': r'greenland\w*|denmark|danish', '尼加拉瓜': r'nicaragua\w*', '海地': r'haiti\w*',
    '圭亞那': r'guyana', '厄瓜多': r'ecuador\w*', '加拿大': r'canad\w*',
    '印度': r'india|indian|modi', '巴基斯坦': r'pakistan\w*', '阿富汗': r'afghan\w*|taliban', '孟加拉': r'bangladesh\w*',
    '緬甸': r'myanmar|burm\w*', '泰國': r'thai\w*', '柬埔寨': r'cambodia\w*', '日本': r'japan\w*', '越南': r'vietnam\w*',
    '敘利亞': r'syria\w*', '伊拉克': r'iraq\w*', '黎巴嫩': r'leban\w*', '土耳其': r'turk(?:ey|ish|iye)',
    '希臘': r'greece|greek', '埃及': r'egypt\w*', '利比亞': r'libya\w*', '蘇丹': r'sudan\w*',
    '衣索比亞': r'ethiopia\w*', '厄利垂亞': r'eritrea\w*', '索馬利亞': r'somali\w*', '剛果': r'congo\w*|drc|m23',
    '盧安達': r'rwanda\w*', '奈及利亞': r'nigerian?s?', '馬利': r'mali', '尼日': r'niger',
    '塞爾維亞／科索沃': r'serbia\w*|kosovo', '波赫': r'bosnia\w*', '亞美尼亞／亞塞拜然': r'armenia\w*|azerbaijan\w*',
    '喬治亞': r'georgian?', '摩爾多瓦': r'moldova\w*|transnistria', '白俄羅斯': r'belarus\w*',
}
_PATTERNS = {name: re.compile(rf'\b(?:{pattern})\b', re.I) for name, pattern in COUNTRIES.items()}


def _time(value):
    try:
        stamp = datetime.fromisoformat(str(value).replace('Z', '+00:00'))
        return stamp if stamp.tzinfo else None
    except (TypeError, ValueError):
        return None


def _volume(market):
    value = market.get('volume')
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0 else 0


def _in_region(question, cfg):
    return any(word in question for word in cfg['poly_kw'])


def candidates(markets, regions):
    """Countries outside every listed region with enough war questions and volume, busiest first."""
    groups = {}
    for m in markets or []:
        q = m.get('question') or ''
        if any(_in_region(q.lower(), cfg) for cfg in regions.values()):
            continue
        for name, pattern in _PATTERNS.items():
            if pattern.search(q):
                groups.setdefault(name, []).append(m)
    out = []
    for name, rows in groups.items():
        volume = sum(map(_volume, rows))
        if len(rows) >= MIN_MARKETS and volume >= MIN_VOLUME:
            top = max(rows, key=_volume)
            out.append({'country': name, 'markets': len(rows), 'volume': round(volume),
                        'top': top.get('question_zh') or top.get('question')})
    return sorted(out, key=lambda r: -r['markets'])


def _retire(series, regions, history, now):
    cutoff = now - timedelta(days=RETIRE_DAYS)
    out = []
    for key, cfg in regions.items():
        scores = []
        for row in history or []:
            at = _time(row.get('ts')) if isinstance(row, dict) else None
            value = (row.get('regions') or {}).get(key) if at else None
            if at and cutoff <= at <= now and isinstance(value, (int, float)) and not isinstance(value, bool):
                scores.append((at, value))
        if len(scores) < RETIRE_MIN_POINTS or scores[0][0] > cutoff + timedelta(days=1) \
                or max(v for _, v in scores) >= RETIRE_MAX_SCORE:
            continue
        days = sorted((day, counts[key]) for day, counts in series.items() if key in counts)
        week = (now - timedelta(days=7)).date().isoformat()
        recent, earlier = [n for d, n in days if d > week], [n for d, n in days if d <= week]
        if len(recent) < 4 or not earlier or max(earlier) < RETIRE_MIN_PEAK:
            continue
        mean = sum(recent) / len(recent)
        if mean <= max(earlier) * RETIRE_DROP:
            out.append({'key': key, 'name': cfg['name'], 'max_score': round(max(v for _, v in scores)),
                        'markets_now': round(mean, 1), 'markets_peak': max(earlier)})
    return out


def update(previous, markets, regions, history, now):
    """Daily market counts per region (30 days) plus this run's suggestions. A failed market fetch (no rows)
    keeps the saved counts and suggests nothing: missing is not zero."""
    previous = previous if isinstance(previous, dict) else {}
    oldest = (now - timedelta(days=SERIES_DAYS)).date().isoformat()
    series = {day: dict(counts) for day, counts in (previous.get('daily_markets') or {}).items()
              if isinstance(counts, dict) and day >= oldest}
    if not markets:
        return {'available': False, 'checked_at': now.isoformat(), 'daily_markets': series,
                'candidates': [], 'retire': []}
    today = series.setdefault(now.astimezone(timezone.utc).date().isoformat(), {})
    for key, cfg in regions.items():
        count = sum(_in_region((m.get('question') or '').lower(), cfg) for m in markets)
        today[key] = max(count, today.get(key, 0))
    return {'available': True, 'checked_at': now.isoformat(), 'daily_markets': series,
            'candidates': candidates(markets, regions), 'retire': _retire(series, regions, history, now)}
