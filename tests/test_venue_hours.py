import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_data as collector
import venue_hours as vh


class ParseTests(unittest.TestCase):
    def test_ranges(self):
        self.assertEqual(vh.parse_range('10:30 AM–9:30 PM'), [[630, 1290]])
        self.assertEqual(vh.parse_range('11 AM–2 AM'), [[660, 1560]])            # past midnight
        self.assertEqual(vh.parse_range('11 AM–2 PM, 5–10 PM'), [[660, 840], [1020, 1320]])
        self.assertEqual(vh.parse_range('12 PM–12 AM'), [[720, 1440]])
        self.assertEqual(vh.parse_range('Closed'), [])                          # a real closed day, not missing
        self.assertEqual(vh.parse_range('Open 24 hours'), [[0, 1440]])
        self.assertIsNone(vh.parse_range('Hours might differ'))
        self.assertIsNone(vh.parse_range(''))

    def test_week_needs_all_days_and_accepts_both_shapes(self):
        days = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']
        week = vh.parse_hours([{d: '11 AM–10 PM'} for d in days])
        self.assertEqual(sorted(week), list('0123456'))
        self.assertEqual(vh.parse_hours({d: '11 AM–10 PM' for d in days}), week)
        self.assertIsNone(vh.parse_hours([{d: '11 AM–10 PM'} for d in days[:6]]))



class ApifyHoursTests(unittest.TestCase):
    def store(self):
        return {'source': 'Google Maps via SerpApi', 'fetched_at': '2026-10-29T00:00:00+00:00',
                'venues': {'A': {'place_id': 'a', 'kind': 'pizza', 'hours': {str(d): [[600, 1320]] for d in range(7)}},
                           'B': {'place_id': 'b', 'kind': 'bar', 'hours': {str(d): [[960, 1560]] for d in range(7)}},
                           'C': {'place_id': 'c', 'kind': 'pizza', 'hours': {str(d): [[660, 1440]] for d in range(7)}}}}

    def test_hours_closure_and_missing_venues(self):
        from datetime import datetime, timezone
        now = datetime(2026, 12, 1, 5, tzinfo=timezone.utc)
        days = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday']
        items = [{'placeId': 'a', 'openingHours': {d: '11 AM–3 AM' for d in days}, 'temporarilyClosed': True},
                 {'placeId': 'b', 'permanentlyClosed': True},
                 {'placeId': 'zzz', 'openingHours': {}}]
        store = vh.apply_apify_hours(self.store(), items, {'a': 'A', 'b': 'B', 'c': 'C'}, now)
        self.assertEqual(store['venues']['A']['hours']['1'], [[660, 1620]])     # past midnight
        self.assertTrue(store['venues']['A']['temporarily_closed'])
        self.assertTrue(store['venues']['B']['permanently_closed'])
        self.assertEqual(store['venues']['C']['hours']['1'], [[660, 1440]])     # not returned: old hours kept
        self.assertEqual(store['errors'], {'C': 'not returned by Apify'})
        self.assertEqual((store['source'], store['fetched_at']), ('Google Maps via Apify', now.isoformat()))

    def test_unreadable_hours_keep_previous(self):
        from datetime import datetime, timezone
        store = vh.apply_apify_hours(self.store(), [{'placeId': 'a', 'openingHours': {'Monday': '??'}}],
                                     {'a': 'A'}, datetime(2026, 12, 1, tzinfo=timezone.utc))
        self.assertEqual(store['venues']['A']['hours']['1'], [[600, 1320]])
        self.assertIn('unreadable', store['errors']['A'])

    def test_all_closed_needs_every_venue_known_closed(self):
        from datetime import datetime, timezone
        store = self.store()
        early = datetime(2026, 12, 1, 11, tzinfo=timezone.utc)          # 06:00 ET: all three closed
        self.assertTrue(vh.all_closed(store, early))
        store['venues']['C']['hours'] = None                             # unknown hours: possibly open
        self.assertFalse(vh.all_closed(store, early))
        self.assertFalse(vh.all_closed({'venues': {}}, early))


class SnapshotTests(unittest.TestCase):
    def test_data_json_gets_hours_without_raw_text(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'h.json'
            path.write_text(json.dumps({'fetched_at': 't', 'venues': {'A': {'kind': 'bar', 'hours': {'0': []}, 'raw': {'x': 1}},
                                                                     'B': {'kind': 'bar'}}}))
            with patch.object(vh, 'HOURS_FILE', path):
                out = collector.stored_venue_hours()
            self.assertEqual(out['venues'], {'A': {'kind': 'bar', 'hours': {'0': []}}})
            path.write_text('{}')
            with patch.object(vh, 'HOURS_FILE', path):
                self.assertIsNone(collector.stored_venue_hours())


if __name__ == '__main__':
    unittest.main()
