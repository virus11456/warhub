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

    def test_runs_once_per_washington_evening_slot(self):
        at = lambda h, m=5: datetime(2026, 12, 2, h, m, tzinfo=timezone.utc)   # UTC; ET = UTC-5 in December
        self.assertEqual(f.apify_slot(at(23), None), (True, 'slot'))            # 18:05 ET
        self.assertEqual(f.apify_slot(at(23, 50), at(23)), (False, 'slot_done'))
        self.assertEqual(f.apify_slot(datetime(2026, 12, 3, 1, 5, tzinfo=timezone.utc), at(23)), (True, 'slot'))  # 20:05 ET, slot 2h ago
        self.assertEqual(f.apify_slot(datetime(2026, 12, 3, 5, 10, tzinfo=timezone.utc), None), (True, 'slot'))  # 00:10 ET
        self.assertEqual(f.apify_slot(at(19), None), (False, 'off_slot'))       # 14:05 ET: no paid run
        self.assertEqual(f.apify_slot(at(2), None), (False, 'off_slot'))        # 21:05 ET
        self.assertLessEqual(len(f.APIFY_SLOTS_ET) * 31, f.APIFY_MONTHLY_RUNS + len(f.APIFY_SLOTS_ET) * 2)
        self.assertLessEqual(f.APIFY_MONTHLY_RUNS * 0.0361, 5.0)                # six-shop compass run inside the free $5

    def test_compass_histogram_moves_after_midnight_hours_to_the_next_day(self):
        rows = [{'hour': h, 'occupancyPercent': 10 + h} for h in list(range(6, 24)) + [0, 1, 2]]
        hist = {'Su': rows, 'Mo': [{'hour': 12, 'occupancyPercent': 0}], 'Sa': [{'hour': 23, 'occupancyPercent': 5},
                                                                               {'hour': 0, 'occupancyPercent': 7}]}
        wk = pt.compass_week(hist)
        self.assertEqual(wk['0'][21], 31)                 # Sunday 21:00
        self.assertEqual(wk['1'][1], 11)                  # Sunday's "1 AM" is Monday 01:00
        self.assertEqual(wk['1'][12], 0)                  # a real 0 stays 0
        self.assertIsNone(wk['0'][1])                     # nothing guessed for Sunday 01:00
        self.assertEqual(wk['0'][0], 7)                   # Saturday's midnight wraps to Sunday
        out = pt.apify_entries([{'placeId': 'a', 'popularTimesHistogram': hist, 'popularTimesLivePercent': 49,
                                 'popularTimesLiveText': 'Not too busy'}], {'a': 'Extreme Pizza'}, NOW,
                               {'Extreme Pizza': {'hours': ALL_DAY}})
        self.assertEqual((out['Extreme Pizza']['live'], out['Extreme Pizza']['usual_week']['1'][1]), (49, 11))
        self.assertEqual(pt.compass_week(None), {})

    def test_compass_opening_hours_list(self):
        store = {'venues': {'Extreme Pizza': {'place_id': 'a', 'kind': 'pizza'}}}
        days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
        rows = [{'day': d, 'hours': '11 AM to 10 PM'} for d in days[:-1]] + [{'day': 'Sunday', 'hours': 'Closed'}]
        vh.apply_apify_hours(store, [{'placeId': 'a', 'openingHours': rows}], {'a': 'Extreme Pizza'}, NOW)
        self.assertEqual(store['venues']['Extreme Pizza']['hours']['1'], [[660, 1320]])
        self.assertEqual(store['venues']['Extreme Pizza']['hours']['0'], [])
        self.assertEqual(store['errors'], {})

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
        w = patch.object(f, 'watchdog_usage', lambda: None); w.start(); self.addCleanup(w.stop)

    def due(self):
        p = patch.object(f, 'apify_slot', lambda now, last: (True, 'slot')); p.start(); self.addCleanup(p.stop)

    async def test_no_token_slot_and_monthly_cap_skip_without_request(self):
        s = Session()
        with patch.dict('os.environ', {'APIFY_TOKEN': ''}):
            self.assertEqual((await f.fetch_popular_times(s, {}))['skipped'], 'no_token')
        recent = {'popular_times': {'fetched_at': datetime.now(timezone.utc).isoformat(), 'entries': {'x': {}}}}
        r = await f.fetch_popular_times(s, recent)
        self.assertIn(r['skipped'], ('off_slot', 'slot_done'))
        self.assertEqual(r['entries'], {'x': {}})
        self.due()
        month = datetime.now(timezone.utc).strftime('%Y-%m')
        capped = {'popular_times': {'usage': {'month': month, 'runs': f.APIFY_MONTHLY_RUNS, 'actor': f.APIFY_ACTOR}}}
        self.assertEqual((await f.fetch_popular_times(s, capped))['skipped'], 'monthly_cap')
        self.assertEqual(s.posts, 0)

    async def test_run_counts_usage_resets_monthly_and_masks_token(self):
        self.due()
        old = {'popular_times': {'usage': {'month': '2000-01', 'runs': 999}}}
        with self.assertLogs('warhub', 'WARNING'):
            r = await f.fetch_popular_times(Session(body=[]), old)
        self.assertEqual((r['usage']['runs'], r['error']), (1, 'empty'))     # HTTP 200 with nothing is an error
        month = datetime.now(timezone.utc).strftime('%Y-%m')
        other = {'popular_times': {'usage': {'month': month, 'runs': 50, 'actor': 'scraperlink~google-maps-scraper'}}}
        with self.assertLogs('warhub', 'WARNING'):
            r = await f.fetch_popular_times(Session(body=[{'placeId': 'nope'}]), other)
        self.assertEqual((r['usage'], r['error']), ({'month': month, 'runs': 1, 'actor': f.APIFY_ACTOR}, 'unmatched'))
        with self.assertLogs('warhub', 'WARNING') as logs:
            r = await f.fetch_popular_times(Session(status=402), {})
        self.assertEqual(r['error'], 'http_402')
        self.assertNotIn('apify_api_SECRET', ''.join(logs.output))


    async def test_spend_guard_stops_or_keeps_only_late_night_slots(self):
        self.due()
        now = datetime.now(timezone.utc)
        reading = lambda used: {'used_usd': used, 'limit_usd': 5.0, 'checked_at': now.isoformat()}
        with patch.object(f, 'watchdog_usage', lambda: reading(4.9)):
            s = Session()
            r = await f.fetch_popular_times(s, {})
        self.assertEqual((r['skipped'], r['budget']['mode'], s.posts), ('budget_stop', 'stop', 0))
        self.assertEqual(f.pizza_source_issue(r, now)['kind'], 'budget_stop')
        evening = datetime(2026, 12, 10, 23, 5, tzinfo=timezone.utc)      # 18:05 ET
        late = datetime(2026, 12, 11, 3, 5, tzinfo=timezone.utc)          # 22:05 ET
        for at, skipped in ((evening, 'budget_saving'), (late, None)):
            class Clock(datetime):
                @classmethod
                def now(cls, tz=None):
                    return at
            usage = {'used_usd': 3.0, 'limit_usd': 5.0, 'checked_at': at.isoformat()}   # pace by the 10th ≈ $1.6
            with patch.object(f, 'datetime', Clock), patch.object(f, 'watchdog_usage', lambda: usage):
                s = Session(body=[])
                if skipped:
                    r = await f.fetch_popular_times(s, {})
                else:
                    with self.assertLogs('warhub', 'WARNING'):
                        r = await f.fetch_popular_times(s, {})
            self.assertEqual((r.get('skipped'), r['budget']['mode'], s.posts), (skipped, 'saving', 0 if skipped else 1))


class SpendPaceTests(unittest.TestCase):
    def test_pace_projection_and_stale_reading(self):
        now = datetime(2026, 12, 5, 15, 0, tzinfo=timezone.utc)
        b = f.apify_budget(now, {'used_usd': 0.291, 'limit_usd': 5.0, 'checked_at': '2026-12-05T12:46:41+00:00'})
        self.assertEqual(b['mode'], 'normal')
        self.assertEqual(b['projected_usd'], 1.95)       # 0.291 × 31 ÷ 4.625 days
        self.assertEqual(f.apify_budget(now, {'used_usd': 1.5, 'limit_usd': 5.0,
                                              'checked_at': now.isoformat()})['mode'], 'saving')
        self.assertIsNone(f.apify_budget(now, {'used_usd': 4.9, 'limit_usd': 5.0,
                                               'checked_at': '2026-11-30T23:00:00+00:00'}))   # last month's bill
        self.assertIsNone(f.apify_budget(now, None))
        self.assertIsNone(f.apify_budget(now, {'used_usd': 'x', 'limit_usd': 5.0, 'checked_at': now.isoformat()}))


class HoursRefreshTests(unittest.IsolatedAsyncioTestCase):
    async def test_monthly_run_asks_for_details_and_saves_hours(self):
        import tempfile, json
        days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'venue_hours.json'
            path.write_text(json.dumps({'source': 'Google Maps via SerpApi', 'venues': {
                'Pizzato Pizza': {'place_id': 'a', 'kind': 'pizza', 'hours': ALL_DAY}}}))
            body = [{'placeId': 'a', 'popularTimes': week(), 'popularTimesLivePercent': 30,
                     'openingHours': [{'day': x, 'hours': '11 AM to 3 AM'} for x in days]}]
            sent = {}
            class S(Session):
                def post(self, url, **kw):
                    sent.update(kw.get('json') or {}); return super().post(url, **kw)
            with patch.dict('os.environ', {'APIFY_TOKEN': 'apify_api_SECRET'}), patch.object(vh, 'HOURS_FILE', path), \
                    patch.object(f, 'apify_slot', lambda now, last: (True, 'slot')):
                r = await f.fetch_popular_times(S(body=body), {})
            self.assertTrue(sent['scrapePlaceDetailPage'])
            self.assertEqual(sent['placeIds'], ['a'])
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
            async def skipped(session, previous): return {**previous['popular_times'], 'skipped': 'off_slot'}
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


class SourceHealthTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        p = patch.dict('os.environ', {'APIFY_TOKEN': 'apify_api_SECRET'}); p.start(); self.addCleanup(p.stop)

    async def test_failed_runs_are_counted_and_use_up_the_slot(self):
        seen = []
        def slot(now, last):
            seen.append(last); return (True, 'slot')
        with patch.object(f, 'apify_slot', slot), self.assertLogs('warhub', 'WARNING'):
            r1 = await f.fetch_popular_times(Session(body=[]), {})
            r2 = await f.fetch_popular_times(Session(body=[]), {'popular_times': r1})
        self.assertEqual((r1['errors_in_row'], r2['errors_in_row']), (1, 2))
        self.assertEqual(r2['first_error_at'], r1['first_error_at'])             # the outage start is kept
        self.assertEqual(seen[1].isoformat(), r1['attempted_at'])                 # a failed attempt counts for spacing
        self.assertEqual(r2['usage']['runs'], 2)
        good = [{'placeId': pid, 'popularTimesHistogram': {'Mo': [{'hour': 12, 'occupancyPercent': 30}]}}
                for pid, v in vh.load()['venues'].items() for pid in [v['place_id']] if v.get('kind') == 'pizza']
        with patch.object(f, 'apify_slot', slot):
            r3 = await f.fetch_popular_times(Session(body=good), {'popular_times': r2})
        self.assertEqual(r3['errors_in_row'], 0)
        self.assertNotIn('error', r3); self.assertNotIn('first_error_at', r3)

    def test_source_issue_rules(self):
        now = datetime(2026, 12, 4, 23, 30, tzinfo=timezone.utc)
        ok = (now - timedelta(hours=2)).isoformat()
        self.assertIsNone(f.pizza_source_issue({'fetched_at': ok}, now))
        self.assertIsNone(f.pizza_source_issue({'fetched_at': ok, 'error': 'empty', 'errors_in_row': 1}, now))  # one hiccup
        issue = f.pizza_source_issue({'fetched_at': ok, 'error': 'empty', 'errors_in_row': 2, 'first_error_at': ok}, now)
        self.assertEqual((issue['kind'], issue['detail'], issue['since']), ('error', 'empty', ok))
        old = (now - timedelta(hours=27)).isoformat()
        self.assertEqual(f.pizza_source_issue({'fetched_at': old}, now)['kind'], 'stale')
        self.assertEqual(f.pizza_source_issue({'skipped': 'monthly_cap', 'fetched_at': ok}, now), {'kind': 'monthly_cap'})
        self.assertIsNone(f.pizza_source_issue({}, now))                          # never ran: unknown, not a fault


class QuickUpdateFailureTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_run_is_saved_and_flagged(self):
        import tempfile, json
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / 'data.json'
            prev_pt = {'fetched_at': (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat(), 'entries': {},
                       'error': 'empty', 'errors_in_row': 1, 'first_error_at': '2026-12-04T23:00:00+00:00',
                       'attempted_at': '2026-12-04T23:00:00+00:00'}
            path.write_text(json.dumps({'updated_at': '2026-12-05T00:00:00+00:00', 'pizza': [], 'popular_times': prev_pt}))
            async def failing(session, previous):
                return {**previous['popular_times'], 'attempted_at': datetime.now(timezone.utc).isoformat(),
                        'error': 'empty', 'errors_in_row': 2, 'usage': {'runs': 5}}
            async def no_feed(session): return {}
            with patch.object(f, 'DATA_FILE', path), patch.object(f, 'fetch_popular_times', failing), \
                    patch.object(f, 'fetch_pizza_feed', no_feed), patch.dict('os.environ', {'WARHUB_NO_NOTIFY': '1'}):
                self.assertTrue(await f.pizza_quick_update())
            after = json.loads(path.read_text())
            self.assertEqual((after['popular_times']['errors_in_row'], after['popular_times']['usage']['runs']), (2, 5))
            self.assertEqual(after['pizza_summary']['source_issue']['kind'], 'error')
            self.assertEqual(after['pizza_summary']['source_issue']['since'], '2026-12-04T23:00:00+00:00')
