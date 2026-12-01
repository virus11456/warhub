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


    def test_live_after_closing_is_kept_and_flagged_after_the_grace_period(self):
        items = [{'placeId': 'b', 'popularTimes': week(), 'popularTimesLivePercent': 40, 'popularTimesLiveText': 'Busy'}]
        hours = {'We, The Pizza': {'hours': CLOSED_BY_NOW}}
        soon = pt.apify_entries(items, {'b': 'We, The Pizza'}, NOW, hours)['We, The Pizza']   # 25 min after closing
        self.assertEqual(soon['live'], 40); self.assertFalse(soon['closed'])
        self.assertTrue(soon['past_closing']); self.assertNotIn('after_hours', soon)
        later = NOW + timedelta(hours=1)
        e = pt.apify_entries(items, {'b': 'We, The Pizza'}, later, hours)
        self.assertTrue(e['We, The Pizza']['after_hours'])
        shops = pt.build_shops({}, {}, [], later, False, e)
        s = next(x for x in shops if x['name'] == 'We, The Pizza')
        self.assertEqual((s['status'], s['is_open'], s['after_hours']), ('after_hours', True, True))
        summary = pt.summarize(shops, {}, False, later)
        self.assertEqual((summary['level'], summary['after_hours']), ('busy', ['We, The Pizza']))
        import alerts
        self.assertEqual([x['name'] for x in alerts.pizza_hot_shops(shops)], ['We, The Pizza'])
        self.assertIn('已過營業時間', alerts.build_pizza_alert([s], {}))

    def test_interval_follows_washington_time_and_closures(self):
        open_all = {'venues': {'A': {'hours': ALL_DAY}}}
        self.assertEqual(f.apify_interval(NOW, open_all), (f.APIFY_EVENING_INTERVAL, 'evening'))          # 21:55
        self.assertEqual(f.apify_interval(datetime(2026, 12, 1, 19, tzinfo=timezone.utc), open_all)[1], 'daytime')  # 14:00
        self.assertEqual(f.apify_interval(datetime(2026, 12, 1, 8, tzinfo=timezone.utc), open_all)[1], 'evening')   # 03:00
        closed = {'venues': {'A': {'hours': CLOSED_BY_NOW}}}
        self.assertEqual(f.apify_interval(datetime(2026, 12, 1, 11, tzinfo=timezone.utc), closed),
                         (f.APIFY_CLOSED_INTERVAL, 'all_closed'))                                           # 06:00
        self.assertLess(f.APIFY_EVENING_INTERVAL, timedelta(hours=1))   # the hourly quick update is never skipped by spacing

    def test_hours_refresh_due_monthly_or_when_not_from_apify(self):
        fresh = {'source': 'Google Maps via Apify', 'fetched_at': (NOW - timedelta(days=3)).isoformat()}
        self.assertFalse(f.venue_hours_due(fresh, NOW))
        self.assertTrue(f.venue_hours_due({**fresh, 'fetched_at': (NOW - timedelta(days=31)).isoformat()}, NOW))
        self.assertTrue(f.venue_hours_due({**fresh, 'source': 'Google Maps via SerpApi'}, NOW))
        self.assertTrue(f.venue_hours_due({}, NOW))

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
        self.assertIn(r['window'], ('evening', 'daytime', 'all_closed'))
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



class HoursRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_monthly_run_asks_for_details_and_saves_hours(self):
        import tempfile, json
        days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'venue_hours.json'
            path.write_text(json.dumps({'source': 'Google Maps via SerpApi', 'venues': {
                'Pizzato Pizza': {'place_id': 'a', 'kind': 'pizza', 'hours': ALL_DAY}}}))
            body = [{'placeId': 'a', 'popularTimes': week(), 'popularTimesLivePercent': 30,
                     'openingHours': {x: '11 AM–3 AM' for x in days}}]
            sent = {}
            class S(Session):
                def post(self, url, **kw):
                    sent.update(kw.get('json') or {}); return super().post(url, **kw)
            with patch.dict('os.environ', {'APIFY_TOKEN': 'apify_api_SECRET'}), patch.object(vh, 'HOURS_FILE', path):
                r = await f.fetch_popular_times(S(body=body), {})
            self.assertTrue(sent['placeDetails'])
            self.assertTrue(r['hours_refreshed'])
            saved = json.loads(path.read_text())
            self.assertEqual((saved['source'], saved['venues']['Pizzato Pizza']['hours']['1']),
                             ('Google Maps via Apify', [[660, 1620]]))


class PizzaMergeTests(unittest.TestCase):
    def test_applies_pizza_fields_only_and_never_older_readings(self):
        import tempfile, json, pizza_merge as pm
        with tempfile.TemporaryDirectory() as d:
            data, hours, state = Path(d) / 'data.json', Path(d) / 'hours.json', Path(d) / 'state.json'
            mine = {'updated_at': 'A', 'score': {'x': 1}, 'pizza': ['new'], 'popular_times': {'fetched_at': '2026-12-01T03:00:00+00:00'},
                    '_notify': {'pizza_pending': {'since': 'p'}, 'bucket': 1}}
            data.write_text(json.dumps(mine)); hours.write_text('{"source": "apify"}')
            with patch.object(pm, 'DATA', data), patch.object(pm, 'HOURS', hours):
                pm.save(state)
                data.write_text(json.dumps({'updated_at': 'B', 'score': {'x': 2}, 'pizza': ['old'],
                                            'popular_times': {'fetched_at': '2026-12-01T02:00:00+00:00'}, '_notify': {'bucket': 7}}))
                pm.apply(state)
                out = json.loads(data.read_text())
                self.assertEqual((out['updated_at'], out['score'], out['pizza']), ('B', {'x': 2}, ['new']))
                self.assertEqual(out['_notify'], {'bucket': 7, 'pizza_pending': {'since': 'p'}, 'pizza_alerted': None,
                                                  'telegram_retry_at': None})
                data.write_text(json.dumps({'pizza': ['newer'], 'popular_times': {'fetched_at': '2026-12-01T04:00:00+00:00'}}))
                pm.apply(state)
                self.assertEqual(json.loads(data.read_text())['pizza'], ['newer'])

class QuickUpdateTests(unittest.IsolatedAsyncioTestCase):
    async def test_quick_update_writes_only_after_a_new_run_and_keeps_the_rest(self):
        import tempfile, json
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'data.json'
            before = {'updated_at': '2026-12-01T02:23:00+00:00', 'score': {'combined_score': 30}, 'pizza': [],
                      'popular_times': {'fetched_at': '2026-12-01T02:00:00+00:00', 'entries': {}}}
            path.write_text(json.dumps(before))
            async def skipped(session, previous): return {**previous['popular_times'], 'skipped': 'interval'}
            with patch.object(f, 'DATA_FILE', path), patch.object(f, 'fetch_popular_times', skipped):
                self.assertFalse(await f.pizza_quick_update())
            self.assertEqual(json.loads(path.read_text()), before)
            entry = pt.apify_entries([{'placeId': 'a', 'popularTimes': week(20), 'popularTimesLivePercent': 60}],
                                     {'a': 'District Pizza Palace'}, datetime.now(timezone.utc), {'District Pizza Palace': {'hours': ALL_DAY}})
            async def ran(session, previous):
                return {'entries': entry, 'usage': {}, 'fetched_at': datetime.now(timezone.utc).isoformat(), 'window': 'evening'}
            with patch.object(f, 'DATA_FILE', path), patch.object(f, 'fetch_popular_times', ran), \
                    patch.dict('os.environ', {'WARHUB_NO_NOTIFY': '1'}):
                self.assertTrue(await f.pizza_quick_update())
            after = json.loads(path.read_text())
            self.assertEqual((after['updated_at'], after['score']), (before['updated_at'], before['score']))
            self.assertEqual(next(x for x in after['pizza'] if x['name'] == 'District Pizza Palace')['busyness'], 60)
            self.assertIn('pizza_updated_at', after); self.assertEqual(after['popular_times']['window'], 'evening')


if __name__ == '__main__':
    unittest.main()
