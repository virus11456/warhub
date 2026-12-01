import asyncio
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_data as f
import pizza_traffic as pt
import venue_hours as vh

NOW = datetime(2026, 12, 1, 2, 55, tzinfo=timezone.utc)          # Monday 21:55 US Eastern
ALL_DAY = {str(d): [[0, 1440]] for d in range(7)}
CLOSED_BY_NOW = {str(d): [[630, 1290]] for d in range(7)}       # 10:30–21:30


def week(value=50):
    return {day: {str(h): value for h in range(6, 24)} for day in pt.APIFY_DAYS}


class ConversionTests(unittest.TestCase):
    def test_usual_week_live_and_unavailable(self):
        items = [{'placeId': 'a', 'popularTimes': week(40), 'popularTimesLivePercent': 72, 'popularTimesLiveText': 'A little busy'},
                 {'placeId': 'b', 'popularTimes': None, 'popularTimesLivePercent': None, 'popularTimesStatus': 'unavailable'},
                 {'placeId': 'zzz', 'popularTimes': week(), 'popularTimesLivePercent': 10}]
        out = pt.apify_entries(items, {'a': 'District Pizza Palace', 'b': 'Highline RxR'}, NOW,
                               {'District Pizza Palace': {'hours': ALL_DAY}, 'Highline RxR': {'hours': ALL_DAY}})
        a = out['District Pizza Palace']
        self.assertEqual((a['live'], a['live_text'], a['source'], a['closed']), (72, 'A little busy', 'apify', False))
        self.assertEqual(a['usual_week']['1'][21], 40)          # Monday 21:00
        self.assertIsNone(a['usual_week']['1'][3])              # hours Google does not list stay missing
        self.assertEqual(pt.usual_at(a['usual_week'], NOW), 40)
        b = out['Highline RxR']
        self.assertIsNone(b['live']); self.assertIsNone(b['usual_week'])   # no data is not 0
        self.assertEqual(len(out), 2)                                      # unknown place ignored

    def test_zero_is_kept_but_closed_shop_gets_no_live(self):
        items = [{'placeId': 'a', 'popularTimes': week(), 'popularTimesLivePercent': 0, 'popularTimesLiveText': 'Not busy'},
                 {'placeId': 'b', 'popularTimes': week(), 'popularTimesLivePercent': 0, 'popularTimesLiveText': 'Less busy than usual'}]
        out = pt.apify_entries(items, {'a': 'Pizzato Pizza', 'b': 'We, The Pizza'}, NOW,
                               {'Pizzato Pizza': {'hours': ALL_DAY}, 'We, The Pizza': {'hours': CLOSED_BY_NOW}})
        self.assertEqual(out['Pizzato Pizza']['live'], 0)
        self.assertIsNone(out['We, The Pizza']['live'])
        self.assertTrue(out['We, The Pizza']['closed'])

    def test_open_at_handles_past_midnight_and_missing_hours(self):
        late = {str(d): [[1080, 1560]] for d in range(7)}        # 18:00–02:00
        after_midnight = datetime(2026, 12, 1, 6, 30, tzinfo=timezone.utc)   # 01:30 ET
        self.assertTrue(vh.open_at(late, after_midnight))
        self.assertFalse(vh.open_at(CLOSED_BY_NOW, NOW))
        self.assertIsNone(vh.open_at(None, NOW))

    def test_shop_built_from_apify_entry(self):
        entry = pt.apify_entries([{'placeId': 'a', 'popularTimes': week(20), 'popularTimesLivePercent': 60,
                                   'popularTimesLiveText': 'Busier than usual'}], {'a': 'District Pizza Palace'}, NOW,
                                 {'District Pizza Palace': {'hours': ALL_DAY}})
        shops = pt.build_shops({}, {}, [], NOW, False, entry)
        s = next(x for x in shops if x['name'] == 'District Pizza Palace')
        self.assertEqual((s['busyness'], s['usual_now'], s['data_source'], s['live_text']), (60, 20, 'apify', 'Busier than usual'))
        self.assertEqual(s['status'], 'spike')                    # 300% of usual and +40 points
        other = next(x for x in shops if x['name'] == 'Pizzato Pizza')
        self.assertIsNone(other['busyness'])

    def test_bars_delta_and_stale_live(self):
        e = pt.apify_entries([{'placeId': 'a', 'popularTimes': week(50), 'popularTimesLivePercent': 22}],
                             {'a': 'Crystal City Sports Pub'}, NOW, {'Crystal City Sports Pub': {'hours': ALL_DAY}})
        rows = f.bars_from_popular(e, NOW)
        crystal = next(r for r in rows if r['name'] == 'Crystal City Sports Pub')
        self.assertEqual((crystal['live_busyness'], crystal['forecasted'], crystal['delta']), (22, 50, -28))
        missing = next(r for r in rows if r['name'] == 'Highline RxR')
        self.assertFalse(missing['live_available']); self.assertIsNone(missing['delta'])
        stale = f.bars_from_popular(e, NOW + timedelta(hours=2))
        self.assertIsNone(next(r for r in stale if r['name'] == 'Crystal City Sports Pub')['live_busyness'])
        reading = f._bar_reading(rows)
        self.assertTrue(reading['available']); self.assertEqual(reading['open_count'], 1)


class Resp:
    def __init__(self, status, body): self.status, self.body = status, body
    async def __aenter__(self): return self
    async def __aexit__(self, *a): pass
    async def json(self, **kw): return self.body
    async def text(self): return 'boom apify_api_SECRET'


class Session:
    def __init__(self, status=200, body=None): self.status, self.body, self.posts = status, body or [], 0
    def post(self, url, **kw):
        self.posts += 1
        return Resp(self.status, self.body)


class BudgetTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p = patch.dict('os.environ', {'APIFY_TOKEN': 'apify_api_SECRET'}); p.start(); self.addCleanup(p.stop)

    async def test_no_token_interval_and_monthly_cap_skip_without_request(self):
        s = Session()
        with patch.dict('os.environ', {'APIFY_TOKEN': ''}):
            self.assertEqual((await f.fetch_popular_times(s, {}))['skipped'], 'no_token')
        recent = {'popular_times': {'fetched_at': datetime.now(timezone.utc).isoformat(), 'entries': {'x': {}}}}
        r = await f.fetch_popular_times(s, recent)
        self.assertEqual((r['skipped'], r['entries']), ('interval', {'x': {}}))
        month = datetime.now(timezone.utc).strftime('%Y-%m')
        capped = {'popular_times': {'usage': {'month': month, 'runs': f.APIFY_MONTHLY_RUNS}}}
        self.assertEqual((await f.fetch_popular_times(s, capped))['skipped'], 'monthly_cap')
        self.assertEqual(s.posts, 0)

    async def test_run_counts_usage_resets_monthly_and_masks_token(self):
        old = {'popular_times': {'usage': {'month': '2000-01', 'runs': 999}}}
        r = await f.fetch_popular_times(Session(body=[]), old)
        self.assertEqual(r['usage']['runs'], 1)
        with self.assertLogs('warhub', 'WARNING') as logs:
            r = await f.fetch_popular_times(Session(status=402), {})
        self.assertEqual(r['error'], 'http_402')
        self.assertNotIn('apify_api_SECRET', ''.join(logs.output))


if __name__ == '__main__':
    unittest.main()
