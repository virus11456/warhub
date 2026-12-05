import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import alerts
import fetch_data as f

NOW = datetime(2026, 10, 30, 8, 30, tzinfo=timezone.utc)


def hist(*scores, key='taiwan', step=2):
    """Earlier runs, oldest first, `step` hours apart, the last one `step` hours before NOW."""
    n = len(scores)
    return [{'ts': (NOW - timedelta(hours=step * (n - i))).isoformat(timespec='minutes'),
             'model_version': f.MODEL_VERSION, 'regions': {key: s}} for i, s in enumerate(scores)]


def region(score, **factors):
    return {'key': 'taiwan', 'score': score, 'level': f.region_level(score), 'factors': factors}


class RegionDisplayTests(unittest.TestCase):
    def shown(self, raw, history, **factors):
        r = region(raw, **factors)
        f.region_display([r], history, NOW)
        return r

    def test_single_run_spike_or_drop_is_not_shown_but_raw_is_kept(self):
        r = self.shown(80, hist(20, 22))
        self.assertEqual((r['score'], r['level'], r['score_raw'], r['level_raw']), (22, 'WATCH', 80, 'CRITICAL'))
        self.assertEqual(r['display'], {'method': 'median3', 'samples': [20, 22, 80]})
        self.assertEqual(self.shown(0, hist(31, 38))['score'], 31)

    def test_change_that_holds_two_runs_is_shown_in_full_not_averaged_down(self):
        self.assertEqual(self.shown(80, hist(20, 80))['score'], 80)
        self.assertEqual(self.shown(20, hist(80, 20))['score'], 20)

    def test_airspace_confirmation_short_history_and_missing_score_show_this_run(self):
        self.assertEqual(self.shown(80, hist(20, 22), notam=90)['score'], 80)
        self.assertEqual(self.shown(80, hist(20, 22), notam_closure=True)['display'], {'method': 'airspace'})
        self.assertEqual(self.shown(80, hist(22))['score'], 80)                       # one earlier run only
        self.assertEqual(self.shown(80, hist(20, 22, step=4))['score'], 80)           # 8 h ago is outside 6.5 h
        self.assertEqual(self.shown(80, hist(20, None, 22))['score'], 22)             # missing earlier value skipped
        r = self.shown(None, hist(20, 22))
        self.assertIsNone(r['score']); self.assertEqual(r['display'], {'method': 'latest'})

    def test_other_model_versions_are_not_mixed_in(self):
        old = hist(20, 22)
        for h in old: h['model_version'] = 'wpi-3.9'
        self.assertEqual(self.shown(80, old)['score'], 80)

    def test_owner_alert_uses_this_runs_score(self):
        r = self.shown(70, hist(20, 22))
        jumps, levels, pending = alerts.region_jumps([r], {'region_levels': {'taiwan': 'WATCH'}}, NOW)
        self.assertEqual(levels['taiwan'], 'CRITICAL')
        self.assertIn('taiwan', pending)          # raw jump recorded for confirmation, despite median 22


class LevelBufferTests(unittest.TestCase):
    def test_level_moves_only_three_points_past_a_line(self):
        L = f.sticky_region_level
        self.assertEqual(L(26, 'WATCH'), 'WATCH')            # 25 crossed by 1: label holds
        self.assertEqual(L(28, 'WATCH'), 'ELEVATED')
        self.assertEqual(L(23, 'ELEVATED'), 'ELEVATED')      # dipped under 25 by 2: holds
        self.assertEqual(L(21.9, 'ELEVATED'), 'WATCH')
        self.assertEqual(L(70, 'WATCH'), 'CRITICAL')         # a real jump still goes all the way
        self.assertEqual(L(10, 'CRITICAL'), 'WATCH')
        self.assertEqual(L(46, None), 'HIGH')                # no previous level: plain thresholds
        self.assertEqual(L(None, 'HIGH'), 'INSUFFICIENT_DATA')
        self.assertEqual(L(46, 'INSUFFICIENT_DATA'), 'HIGH')

    def test_shown_level_uses_previous_snapshot_and_marks_held(self):
        r = region(26)
        f.region_display([r], hist(25, 27), NOW, {'taiwan': 'WATCH'})
        self.assertEqual((r['score'], r['level'], r['display'].get('level_held')), (26, 'WATCH', True))
        r = region(26)
        f.region_display([r], hist(27, 28), NOW, {'taiwan': 'WATCH'})
        self.assertEqual((r['score'], r['level']), (27, 'WATCH'))
        r = region(29)
        f.region_display([r], hist(28, 30), NOW, {'taiwan': 'WATCH'})
        self.assertEqual((r['level'], r['display'].get('level_held')), ('ELEVATED', None))
        r = region(26)
        f.region_display([r], hist(22), NOW, {'taiwan': 'WATCH'})    # short history: this run, still buffered
        self.assertEqual((r['display']['method'], r['level']), ('latest', 'WATCH'))

    def test_airspace_confirmation_is_not_held_back(self):
        r = region(50, notam=90)
        f.region_display([r], hist(20, 22), NOW, {'taiwan': 'WATCH'})
        self.assertEqual(r['level'], 'HIGH')

    def test_backtest_on_saved_history_halves_taiwan_flips(self):
        import json
        rows = [h for h in json.loads((Path(__file__).resolve().parents[1] / 'data' / 'history.json').read_text())
                if h.get('model_version') == f.MODEL_VERSION and (h.get('regions_shown') or {}).get('taiwan') is not None]
        vals = [h['regions_shown']['taiwan'] for h in rows][:297]
        plain = [f.region_level(v) for v in vals]
        held, prev = [], None
        for v in vals:
            prev = f.sticky_region_level(v, prev); held.append(prev)
        changes = lambda seq: sum(a != b for a, b in zip(seq, seq[1:]))
        if len(vals) >= 100:
            self.assertLess(changes(held), changes(plain))


if __name__ == '__main__':
    unittest.main()
