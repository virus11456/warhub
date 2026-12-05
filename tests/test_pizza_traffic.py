import asyncio
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_data as collector
import pizza_traffic as pt

# Wednesday 2026-10-28 20:00 in Washington (EDT, UTC-4)
NOW = datetime(2026, 10, 29, 0, 0, tzinfo=timezone.utc)
NAME = 'We, The Pizza'


def week(value=30):
    """BestTime week_raw2: Monday=0, slots start at 6 AM."""
    return [{'day_int': d, 'day_raw': [value] * 24} for d in range(7)]


def venues(*names, usual=30):
    return {'venues': {n: {'venue_id': 'v' + str(i), 'usual_week': pt.usual_week_from_besttime(week(usual))}
                       for i, n in enumerate(names)}}


class WeekConversionTests(unittest.TestCase):
    def test_besttime_days_map_to_sunday_based_clock_hours(self):
        raw = [{'day_int': 0, 'day_raw': list(range(24))}]          # Monday 6 AM … Tuesday 5 AM
        usual = pt.usual_week_from_besttime(raw)
        self.assertEqual(usual['1'][6], 0)                          # Monday 06:00 is slot 0
        self.assertEqual(usual['1'][23], 17)
        self.assertEqual(usual['2'][0], 18)                         # after midnight belongs to Tuesday
        self.assertEqual(usual['2'][5], 23)
        self.assertIsNone(usual['1'][0])                            # Monday 00:00 came from Sunday's row, absent here

    def test_invalid_rows_and_values_are_dropped(self):
        self.assertIsNone(pt.usual_week_from_besttime([{'day_int': 9, 'day_raw': [1] * 24}, {'day_int': 1, 'day_raw': [1]}]))
        usual = pt.usual_week_from_besttime([{'day_int': 2, 'day_raw': [140, -1, 0] + [None] * 21}])
        self.assertEqual(usual['3'][6:9], [None, None, 0])          # 0 is a real empty hour

    def test_usual_at_uses_washington_time(self):
        usual = pt.usual_week_from_besttime(week(0))
        usual['3'][20] = 44                                         # Wednesday 20:00 local
        self.assertEqual(pt.usual_at(usual, NOW), 44)


class ShopTests(unittest.TestCase):
    def test_status_needs_both_ratio_and_gap(self):
        self.assertEqual(pt.shop_status(10, 5)[0], 'normal')        # 200% but only +5
        self.assertEqual(pt.shop_status(36, 35)[0], 'normal')       # low absolute value, usual for the hour
        self.assertEqual(pt.shop_status(10, 35)[0], 'quiet')
        self.assertEqual(pt.shop_status(50, 30), ('busy', 167, None))
        self.assertEqual(pt.shop_status(70, 30), ('spike', 233, 'HIGH'))
        self.assertEqual(pt.shop_status(90, 30), ('spike', 300, 'EXTREME'))
        self.assertEqual(pt.shop_status(45, None), ('normal', None, None))

    def test_missing_setup_off_hours_and_failure_are_distinct(self):
        none = pt.build_shops({}, {}, None, NOW, True)
        self.assertTrue(all(s['status'] == 'setup_needed' for s in none))
        self.assertTrue(all(s['status'] == 'setup_needed' for s in pt.build_shops({}, {}, None, NOW, False)))
        waiting = pt.build_shops({}, venues(NAME), None, NOW, False)
        self.assertEqual(waiting[0]['status'], 'waiting')
        failed = pt.build_shops({NAME: {'error': True, 'error_message': 'quota'}}, venues(NAME), None, NOW, True)
        self.assertEqual((failed[0]['status'], failed[0]['error_message'], failed[0]['is_open']), ('unavailable', 'quota', None))
        closed = pt.build_shops({NAME: {'live_available': False, 'open': 'Closed'}}, venues(NAME), None, NOW, True)
        self.assertEqual((closed[0]['status'], closed[0]['is_open']), ('closed', False))

    def test_live_reading_joins_24h_history_and_old_points_drop(self):
        prev = [{'name': NAME, 'hourly_24h': [{'at': (NOW - timedelta(hours=30)).isoformat(), 'v': 9},
                                              {'at': (NOW - timedelta(hours=2)).isoformat(), 'v': 0}]}]
        shop = pt.build_shops({NAME: {'live_available': True, 'live_busyness': 50}}, venues(NAME), prev, NOW, True)[0]
        self.assertEqual([p['v'] for p in shop['hourly_24h']], [0, 50])
        self.assertEqual((shop['busyness'], shop['usual_now'], shop['status'], shop['data_source']), (50, 30, 'busy', 'besttime'))

    def test_summary_index_needs_two_comparable_shops(self):
        two = ['We, The Pizza', 'Extreme Pizza']
        shops = pt.build_shops({two[0]: {'live_available': True, 'live_busyness': 60},
                                two[1]: {'live_available': True, 'live_busyness': 30}}, venues(*two), None, NOW, True)
        s = pt.summarize(shops, venues(*two), True, NOW)
        # one shop at 200% alone is "busy", not a block-wide spike
        self.assertEqual((s['state'], s['level'], s['index'], s['live_count']), ('ok', 'busy', 50.0, 2))
        self.assertEqual((s['window'], s['hot_count']), ('evening', 1))
        one = pt.summarize(shops[:1], venues(two[0]), True, NOW)
        self.assertIsNone(one['index'])
        self.assertEqual(pt.summarize([], {}, True, NOW)['state'], 'setup_needed')
        self.assertEqual(pt.summarize([], venues(NAME), False, NOW)['state'], 'off_hours')
        self.assertEqual(pt.spike_events(shops)[0]['place_name'], two[0])


class TimeWeightTests(unittest.TestCase):
    def shop(self, name, pct, status, at):
        return {'name': name, 'busyness': 50, 'percentage_of_usual': pct, 'status': status, 'recorded_at': at.isoformat()}

    def test_window_by_us_eastern_hour(self):
        et = lambda h: datetime(2026, 12, 4, h, 30, tzinfo=pt.ET)
        self.assertEqual([pt.reading_window(et(h)) for h in (12, 18, 20, 21, 22, 0, 4, 9)],
                         ['meal', 'meal', 'evening', 'evening', 'late', 'late', 'late', 'evening'])
        self.assertIsNone(pt.reading_window(None))

    def test_meal_rush_discounts_and_needs_two_real_spikes(self):
        at = datetime(2026, 12, 4, 18, 28, tzinfo=pt.ET)
        shops = [self.shop('A', 200, 'spike', at), self.shop('B', 160, 'busy', at), self.shop('C', 100, 'normal', at)]
        s = pt.summarize(shops, {}, True, at)
        self.assertEqual((s['window'], s['level'], s['hot_count']), ('meal', 'busy', 2))
        self.assertEqual(s['index'], round((100 + 60) * 0.5 / 3, 1))
        shops[1] = self.shop('B', 210, 'spike', at)
        self.assertEqual(pt.summarize(shops, {}, True, at)['level'], 'spike')
        three = [self.shop(n, 160, 'busy', at) for n in 'ABC']   # three shops busy at once still counts
        self.assertEqual(pt.summarize(three, {}, True, at)['level'], 'spike')

    def test_late_night_weighs_more_and_two_hot_shops_make_a_spike(self):
        at = datetime(2026, 12, 4, 23, 5, tzinfo=pt.ET)
        shops = [self.shop('A', 160, 'busy', at), self.shop('B', 170, 'after_hours', at), self.shop('C', 90, 'quiet', at)]
        s = pt.summarize(shops, {}, True, at)
        self.assertEqual((s['window'], s['level'], s['hot_count']), ('late', 'spike', 2))
        self.assertEqual(s['index'], round((60 + 70) * 1.5 / 3, 1))
        many = [self.shop(str(i), 300, 'spike', at) for i in range(3)]
        self.assertEqual(pt.summarize(many, {}, True, at)['index'], 100.0)

    def test_first_compass_run_reads_busy_not_spike(self):
        # 2026-12-04 18:27 ET: only Domino's doubled its usual hour during the dinner rush
        at = datetime(2026, 12, 4, 23, 27, tzinfo=timezone.utc)
        rows = [('Domino', 200, 'spike'), ('We', 112, 'normal'), ('District', 128, 'normal'),
                ('Papa', 100, 'normal'), ('Extreme', 61, 'normal'), ('Pizzato', 20, 'quiet')]
        s = pt.summarize([self.shop(n, p, st, at) for n, p, st in rows], {}, True, at)
        self.assertEqual((s['level'], s['window'], s['index']), ('busy', 'meal', 11.7))


class ConfirmAndContextTests(unittest.TestCase):
    def s(self, level, at):
        return {'level': level, 'queried_at': at}

    def test_rush_needs_two_rounds_in_a_row(self):
        a, b = '2026-12-04T23:05:00+00:00', '2026-12-05T01:05:00+00:00'
        first = pt.confirm_level(self.s('spike', a), {'level': 'normal', 'queried_at': '2026-12-04T21:00:00+00:00'})
        self.assertEqual((first['level'], first['raw_level'], first.get('confirming')), ('busy', 'spike', True))
        second = pt.confirm_level(self.s('spike', b), first)
        self.assertEqual((second['level'], second.get('confirming')), ('spike', None))
        # a rebuild of the same round keeps that round's decision
        again = pt.confirm_level(self.s('spike', b), second)
        self.assertEqual(again['level'], 'spike')
        self.assertEqual(pt.confirm_level(self.s('spike', a), first)['level'], 'busy')
        # too far apart, or no previous round: not confirmed
        late = pt.confirm_level(self.s('spike', '2026-12-05T06:00:00+00:00'), first)
        self.assertEqual(late['level'], 'busy')
        self.assertEqual(pt.confirm_level(self.s('spike', a), None)['level'], 'busy')
        # other levels pass through
        self.assertEqual(pt.confirm_level(self.s('normal', b), first)['level'], 'normal')
        self.assertIsNone(pt.confirm_level(self.s(None, None), None)['level'])

    def test_usually_busy_context(self):
        et = lambda *a: datetime(*a, tzinfo=pt.ET)
        self.assertEqual(pt.busy_context(et(2026, 12, 4, 18)), 'friday_night')
        self.assertIsNone(pt.busy_context(et(2026, 12, 4, 12)))
        self.assertEqual(pt.busy_context(et(2026, 12, 5, 20)), 'weekend')
        self.assertEqual(pt.busy_context(et(2026, 11, 26, 19)), 'holiday')     # Thanksgiving
        self.assertEqual(pt.busy_context(et(2026, 5, 25, 19)), 'holiday')      # Memorial Day
        self.assertEqual(pt.busy_context(et(2026, 12, 25, 1)), 'holiday')
        self.assertIsNone(pt.busy_context(et(2026, 12, 2, 22)))
        self.assertIsNone(pt.busy_context(None))

    def test_thin_sample_flag(self):
        at = datetime(2026, 12, 2, 23, 0, tzinfo=pt.ET)
        shop = lambda n: {'name': n, 'busyness': 40, 'percentage_of_usual': 100, 'status': 'normal', 'recorded_at': at.isoformat()}
        self.assertTrue(pt.summarize([shop('A'), shop('B')], {}, True, at)['thin'])
        self.assertFalse(pt.summarize([shop('A'), shop('B'), shop('C')], {}, True, at)['thin'])
        self.assertFalse(pt.summarize([], {}, True, at)['thin'])


class LogTests(unittest.TestCase):
    shops = [{'name': 'A', 'busyness': 100, 'percentage_of_usual': 200, 'status': 'spike'},
             {'name': 'B', 'busyness': 40, 'percentage_of_usual': 100, 'status': 'normal'},
             {'name': 'C', 'busyness': None, 'percentage_of_usual': None, 'status': 'closed'}]

    def test_only_busy_or_rush_rounds_are_logged_once_per_round(self):
        s1 = {'level': 'busy', 'raw_level': 'busy', 'queried_at': '2026-12-04T23:27:56+00:00', 'index': 11.7,
              'window': 'meal', 'context': 'friday_night', 'live_count': 6}
        log = pt.update_log(None, s1, self.shops)
        self.assertEqual(len(log), 1)
        self.assertEqual((log[0]['at'], log[0]['level'], [x['name'] for x in log[0]['shops']], log[0]['review']),
                         ('2026-12-04T23:27:56+00:00', 'busy', ['A'], None))
        log[0]['review'] = 'none_found'
        again = pt.update_log(log, dict(s1, index=12.0), self.shops)   # same round rebuilt: replaced, review kept
        self.assertEqual((len(again), again[0]['index'], again[0]['review']), (1, 12.0, 'none_found'))
        quiet = pt.update_log(again, {'level': 'normal', 'queried_at': '2026-12-05T01:00:00+00:00'}, self.shops)
        self.assertEqual(len(quiet), 1)
        rush = pt.update_log(quiet, {'level': 'busy', 'raw_level': 'spike', 'confirming': True,
                                     'queried_at': '2026-12-05T01:00:00+00:00'}, self.shops)
        self.assertEqual([e['raw_level'] for e in rush], ['busy', 'spike'])
        self.assertEqual(pt.update_log(rush, {'level': None, 'queried_at': None}, []), rush)

    def test_log_keeps_the_newest_entries(self):
        log = []
        for i in range(pt.LOG_LIMIT + 5):
            log = pt.update_log(log, {'level': 'busy', 'queried_at': f'2026-12-{1 + i // 24:02d}T{i % 24:02d}:00:00+00:00'}, self.shops)
        self.assertEqual(len(log), pt.LOG_LIMIT)
        self.assertEqual(log[-1]['at'], '2026-12-03T16:00:00+00:00')


class FeedTests(unittest.TestCase):
    def payload(self, live=None, minutes_ago=10, name=NAME):
        rows = [{'hour': h, 'popularity': 30} for h in range(6, 24)]
        return {'data': [{'name': name, 'current_popularity': live,
                          'recorded_at': (NOW - timedelta(minutes=minutes_ago)).isoformat().replace('+00:00', 'Z'),
                          'baseline_popular_times': {str(d): rows for d in range(7)}},
                         {'name': 'Not one of ours', 'current_popularity': 90}]}

    def test_feed_is_main_source_and_own_data_fills_gaps(self):
        feed = pt.feed_shops(self.payload(live=72))
        self.assertEqual(list(feed), [NAME])
        shop = pt.build_shops({}, {}, None, NOW, True, feed)[0]
        self.assertEqual((shop['busyness'], shop['data_source'], shop['usual_now'], shop['status']), (72, 'feed', 30, 'spike'))
        self.assertEqual(shop['recorded_at'], (NOW - timedelta(minutes=10)).isoformat())   # original observation time
        self.assertEqual(pt.summarize([shop], {}, True, NOW)['state'], 'ok')
        # The feed is the main source; our own reading fills in only where the feed has no live value.
        both = pt.build_shops({NAME: {'live_available': True, 'live_busyness': 40}}, venues(NAME), None, NOW, True, feed)[0]
        self.assertEqual((both['busyness'], both['data_source']), (72, 'feed'))
        quiet_feed = pt.feed_shops(self.payload(live=None))
        own = pt.build_shops({NAME: {'live_available': True, 'live_busyness': 40}}, venues(NAME), None, NOW, True, quiet_feed)[0]
        self.assertEqual((own['busyness'], own['data_source']), (40, 'besttime'))

    def test_stale_or_missing_feed_live_is_not_now(self):
        for feed in (pt.feed_shops(self.payload(live=72, minutes_ago=200)), pt.feed_shops(self.payload(live=None))):
            shops = pt.build_shops({}, {}, None, NOW, True, feed)
            shop = next(s for s in shops if s['name'] == NAME)
            self.assertEqual((shop['busyness'], shop['status'], shop['data_source']), (None, 'baseline_only', 'none'))
            self.assertIsNotNone(shop['usual_week'])
            self.assertEqual(pt.summarize(shops, {}, True, NOW)['state'], 'baseline_only')
        self.assertEqual(pt.feed_shops({'data': [{'name': NAME, 'current_popularity': 0}]})[NAME]['live'], 0)   # 0 is valid

    def test_health_reports_baseline_only_as_partial(self):
        from data_quality import source_health
        h = source_health({'pizza': [{}], 'pizza_summary': {'state': 'baseline_only'}})['pizza']
        self.assertEqual(h['status'], 'partial')


class FetchPizzaTests(unittest.TestCase):
    def run_fetch(self, store, et_hour, key='k'):
        calls = []
        async def live(session, k, venue):
            calls.append(venue['name']); return {'live_available': True, 'live_busyness': 40}
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'v.json'; path.write_text(json.dumps(store))
            async def no_feed(session): return {}
            with patch.object(pt, 'VENUES_FILE', path), patch.object(collector, 'besttime_live', live), \
                 patch.object(collector, 'fetch_pizza_feed', no_feed), \
                 patch.object(collector, 'besttime_et_hour', lambda: et_hour), patch.dict('os.environ', {'BESTTIME_API_KEY': key}):
                return asyncio.run(collector.fetch_pizza(None, None)), calls

    def test_only_set_up_venues_are_queried_in_window(self):
        out, calls = self.run_fetch(venues(NAME), 20)
        self.assertEqual(calls, ['We, The Pizza'])                  # one credit, not six
        self.assertEqual(out['summary']['live_count'], 1)

    def test_no_query_off_hours_or_before_setup(self):
        self.assertEqual(self.run_fetch(venues(NAME), 9)[1], [])
        out, calls = self.run_fetch({}, 20)
        self.assertEqual((calls, out['summary']['state']), ([], 'setup_needed'))


class SetupTests(unittest.TestCase):
    def test_targets_skip_ready_venues_unless_redo(self):
        import besttime_setup as setup
        pizza, bars = setup.targets('all', venues(NAME), True)
        self.assertNotIn(NAME, [n for n, _ in pizza])
        self.assertEqual(len(pizza) + len(bars), 5 + len(collector.PENTAGON_BARS))
        pizza, bars = setup.targets('pizza', venues(NAME), False)
        self.assertEqual((len(pizza), bars), (6, []))


if __name__ == '__main__':
    unittest.main()


class HealthTests(unittest.TestCase):
    def test_setup_needed_is_not_an_outage(self):
        from data_quality import source_health
        h = source_health({'pizza': [], 'pizza_summary': {'state': 'setup_needed'}})['pizza']
        self.assertEqual(h['status'], 'not_configured')
        h = source_health({'pizza': [{}], 'pizza_summary': {'state': 'no_live', 'live_count': 0, 'total': 6}})['pizza']
        self.assertEqual(h['status'], 'unavailable')

    def test_digest_says_not_set_up(self):
        import alerts
        self.assertIn('尚未在 BestTime 建檔', alerts._fmt_pizza_shops([{}], {'status': 'not_configured'}))

