import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import fetch_data as f

CFG = f.REGIONS['taiwan']


def market(q, yes, volume=1_000_000, end='2099-01-01T00:00:00Z'):
    return {'question': q, 'question_zh': q + '（中）', 'yes_price': yes, 'volume': volume, 'end_date': end, 'slug': q[:10]}


class WarOddsTests(unittest.TestCase):
    def test_picks_highest_direct_outbreak_market(self):
        odds = f.region_war_odds(CFG, [market('Will China invade Taiwan by 2027?', .085),
                                       market('Will China blockade Taiwan by 2027?', .21)])
        self.assertEqual(odds['prob'], 21.0)
        self.assertEqual(odds['question'], 'Will China blockade Taiwan by 2027?')
        self.assertEqual(odds['question_zh'], 'Will China blockade Taiwan by 2027?（中）')

    def test_ignores_thin_inverted_expired_and_indirect_markets(self):
        self.assertIsNone(f.region_war_odds(CFG, [
            market('Will China invade Taiwan by 2027?', .9, volume=99_999),           # too thin
            market('China x Taiwan ceasefire by 2027?', .01),                         # inverted peace price
            market('Will China invade Taiwan by 2020?', .9, end='2020-01-01T00:00:00Z'),  # expired
            market('Will Taiwan hold military drills in 2027?', .95),                 # not an outbreak question
            market('Will China invade Japan by 2027?', .9),                           # other region
        ]))

    def test_zero_is_a_valid_reading(self):
        self.assertEqual(f.region_war_odds(CFG, [market('Will China invade Taiwan by 2027?', 0)])['prob'], 0.0)

    def test_regions_carry_war_odds(self):
        regions = f.build_region_risks([market('Will China invade Taiwan by 2027?', .3)], {}, {}, {})
        self.assertEqual(next(r for r in regions if r['key'] == 'taiwan')['war_odds']['prob'], 30.0)
        self.assertIsNone(next(r for r in regions if r['key'] == 'korea')['war_odds'])


if __name__ == '__main__':
    unittest.main()
