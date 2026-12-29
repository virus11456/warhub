import asyncio
import re
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts'))
import alerts
import fetch_data as f
import region_watch as rw
from gdelt_event_intensity import REGION_RULES
from news_sampling import QUERIES, TOPICS
from scoring import market_risk

NOW = datetime(2026, 12, 29, 18, tzinfo=timezone.utc)


def market(q, volume=100_000):
    return {'question': q, 'volume': volume, 'yes_price': .1, 'no_price': .9}


VENEZUELA = [market(f'Will the US strike Venezuela by January {d}, 2027?') for d in range(1, 7)]


class RegionListTests(unittest.TestCase):
    def test_every_region_is_wired_everywhere(self):
        html = (ROOT / 'index.html').read_text(encoding='utf-8')
        globe = re.search(r'const WARMAP_REGION_GEO = \{(.*?)\n\};', html, re.S).group(1)
        on_globe = set(re.findall(r'^\s*(\w+):', globe, re.M))
        keys = set(f.REGIONS)
        self.assertIn('cuba', keys)
        for other in (set(f.REGION_FIRS), set(QUERIES), set(TOPICS), set(REGION_RULES), on_globe):
            self.assertEqual(other, keys)

    def test_cuba_markets_and_procedural_questions(self):
        self.assertIsNotNone(market_risk(market('Will the U.S. invade Cuba in 2027?')))
        for q in ('Trump impeached over Cuba strikes by June 30?', 'Congress passes Cuba War Powers Resolution by March 31, 2027?',
                  'UN General Assembly condemns US strikes on Cuba by March 31, 2027?'):
            self.assertIsNone(market_risk(market(q)), q)

    def test_caribbean_does_not_swallow_florida(self):
        self.assertEqual(f._region_from_latlon(22, -80), '加勒比海')
        self.assertEqual(f._region_from_latlon(25.8, -80.3), '北美')


class WatchTests(unittest.TestCase):
    def run_watch(self, markets, previous=None, history=(), now=NOW):
        return rw.update(previous, markets, f.REGIONS, list(history), now)

    def test_unlisted_country_with_many_markets(self):
        out = self.run_watch(VENEZUELA + [market('Will Russia invade Ukraine again?')])
        self.assertEqual([(c['country'], c['markets']) for c in out['candidates']], [('委內瑞拉', 6)])
        self.assertEqual(self.run_watch(VENEZUELA[:4])['candidates'], [])                                  # too few
        self.assertEqual(self.run_watch([{**m, 'volume': 10} for m in VENEZUELA])['candidates'], [])       # too thin
        self.assertEqual(self.run_watch([market(f'US strike on Cuba by {d}?') for d in range(9)])['candidates'], [])

    def test_cuba_would_have_been_caught(self):
        regions = {k: v for k, v in f.REGIONS.items() if k != 'cuba'}
        with patch.dict(rw._PATTERNS, {'古巴': re.compile(r'\bcuban?\b', re.I)}):
            rows = [market(f'US x Cuba effective ceasefire continues through {d}?') for d in range(6)]
            self.assertEqual(rw.update(None, rows, regions, [], NOW)['candidates'][0]['country'], '古巴')

    def test_failed_market_fetch_is_not_zero_markets(self):
        first = self.run_watch(VENEZUELA)
        out = self.run_watch([], first)
        self.assertFalse(out['available']); self.assertEqual(out['daily_markets'], first['daily_markets'])

    def quiet(self, peak, recent, top=20):
        days = {(NOW - timedelta(days=d)).date().isoformat(): {'cuba': recent if d < 7 else peak} for d in range(1, 25)}
        history = [{'ts': (NOW - timedelta(hours=6 * i)).isoformat(), 'regions': {'cuba': top}} for i in range(60, -1, -1)]
        return self.run_watch([market('Will the U.S. invade Cuba in 2027?')], {'daily_markets': days}, history)['retire']

    def test_retire_needs_low_scores_and_vanishing_markets(self):
        self.assertEqual([r['key'] for r in self.quiet(12, 1)], ['cuba'])
        self.assertEqual(self.quiet(12, 10), [])            # still many markets
        self.assertEqual(self.quiet(12, 1, top=30), [])     # score still elevated
        self.assertEqual(self.quiet(2, 1), [])              # never had many markets


class OwnerAlertTests(unittest.TestCase):
    def test_two_runs_then_cooldown(self):
        watch = rw.update(None, VENEZUELA, f.REGIONS, [], NOW)
        hits, pending = alerts.region_watch_hits(watch, {}, NOW)
        self.assertEqual(hits, [])
        hits, _ = alerts.region_watch_hits(watch, {'region_watch_pending': pending}, NOW)
        text = alerts.build_region_watch_alert(hits)
        self.assertIn('考慮新增「委內瑞拉」', text); self.assertIn('6 題', text)
        done = {'region_watch_alerted': {'add:委內瑞拉': NOW.isoformat()}}
        self.assertEqual(alerts.region_watch_hits(watch, done, NOW + timedelta(days=5)), ([], {}))
        self.assertEqual(alerts.region_watch_hits({'available': False}, {'region_watch_pending': pending}, NOW), ([], pending))

    def test_tagged_region_is_never_suggested_for_removal(self):
        watch = {'available': True, 'candidates': [], 'retire': [
            {'key': k, 'name': k, 'max_score': 10, 'markets_now': 1, 'markets_peak': 9} for k in ('cuba', 'korea')]}
        with patch.object(alerts, 'hot_wars', return_value={'cuba': 'strike'}):
            _, pending = alerts.region_watch_hits(watch, {}, NOW)
        self.assertEqual(set(pending), {'retire:korea'})

    def test_sent_only_to_owner_and_recorded(self):
        watch = rw.update(None, VENEZUELA, f.REGIONS, [], NOW)
        prev = {'bucket': None, 'region_watch_pending': {'add:委內瑞拉': NOW.isoformat()}}
        with patch.object(alerts, '_send_all', AsyncMock(return_value={'x': True})) as send:
            state = asyncio.run(alerts.run_notifications({'region_watch': watch, 'updated_at': NOW.isoformat()}, prev))
        call = next(c for c in send.await_args_list if c.args[0] and '地區清單建議' in c.args[0][0])
        self.assertEqual(call.kwargs['tg_chats'], [alerts.TELEGRAM_CHAT_ID]); self.assertFalse(call.kwargs['discord'])
        self.assertIn('add:委內瑞拉', state['region_watch_alerted'])

    def test_new_region_first_seen_does_not_count_as_a_jump(self):
        region = {'key': 'cuba', 'name': '美古衝突', 'level': 'HIGH', 'score': 60, 'factors': {'notam_closure': True}}
        jumps, levels, pending = alerts.region_jumps([region], {'region_levels': {'taiwan': 'WATCH'}}, NOW)
        self.assertEqual((jumps, pending, levels['cuba']), ([], {}, 'HIGH'))

    def test_strike_label_in_digest(self):
        self.assertEqual(alerts.hot_wars().get('cuba'), 'strike')


if __name__ == '__main__':
    unittest.main()
