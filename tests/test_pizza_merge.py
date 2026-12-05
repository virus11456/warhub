import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import pizza_merge


def snapshot(fetched, attempted=None, busyness=None, extra=None):
    return {'updated_at': 'x', 'other': extra or 'full',
            'pizza': [{'name': 'Pizzato Pizza', 'busyness': busyness}],
            'popular_times': {'fetched_at': fetched, 'attempted_at': attempted or fetched}}


class PizzaMergeTests(unittest.TestCase):
    def run_merge(self, remote, local, newer_only):
        with tempfile.TemporaryDirectory() as d:
            data, state = Path(d) / 'data.json', Path(d) / 'state.json'
            with patch.object(pizza_merge, 'DATA', data), patch.object(pizza_merge, 'HOURS', Path(d) / 'h.json'):
                data.write_text(json.dumps(remote))
                pizza_merge.save(state)
                data.write_text(json.dumps(local))
                pizza_merge.apply(state, newer_only)
                return json.loads(data.read_text())

    def test_full_update_keeps_its_aged_out_reading_when_relay_has_the_same_one(self):
        # The relay committed live 3 at 05:10; the full run at 15:16 reused that reading and aged it out.
        remote = snapshot('2026-12-05T05:10:00+00:00', busyness=3)
        local = snapshot('2026-12-05T05:10:00+00:00', busyness=None)
        out = self.run_merge(remote, local, newer_only=True)
        self.assertIsNone(out['pizza'][0]['busyness'])

    def test_full_update_takes_a_strictly_newer_relay_reading(self):
        remote = snapshot('2026-12-05T23:05:00+00:00', busyness=40)
        local = snapshot('2026-12-05T21:05:00+00:00', busyness=None, extra='new full data')
        out = self.run_merge(remote, local, newer_only=True)
        self.assertEqual(out['pizza'][0]['busyness'], 40)
        self.assertEqual(out['other'], 'new full data')

    def test_full_update_takes_a_newer_failed_attempt(self):
        remote = snapshot('2026-12-05T21:05:00+00:00', attempted='2026-12-05T23:05:00+00:00', busyness=None)
        local = snapshot('2026-12-05T21:05:00+00:00', busyness=None)
        out = self.run_merge(remote, local, newer_only=True)
        self.assertEqual(out['popular_times']['attempted_at'], '2026-12-05T23:05:00+00:00')

    def test_relay_still_applies_an_equal_reading_and_never_an_older_one(self):
        same = self.run_merge(snapshot('2026-12-05T23:05:00+00:00', busyness=40),
                              snapshot('2026-12-05T23:05:00+00:00', busyness=None), newer_only=False)
        self.assertEqual(same['pizza'][0]['busyness'], 40)
        older = self.run_merge(snapshot('2026-12-05T21:05:00+00:00', busyness=40),
                               snapshot('2026-12-05T23:05:00+00:00', busyness=7), newer_only=False)
        self.assertEqual(older['pizza'][0]['busyness'], 7)


if __name__ == '__main__':
    unittest.main()
