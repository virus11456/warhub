import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import alerts

NOW = datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc)


def region(key, prob):
    odds = None if prob is None else {'prob': prob, 'question': 'Will China invade Taiwan by 2027?',
                                      'question_zh': '中國會在 2027 年前入侵台灣嗎？', 'end_date': '2028-01-01T04:59:00Z'}
    return {'key': key, 'name': key, 'flag': '', 'war_odds': odds}


class WarOddsRuleTests(unittest.TestCase):
    def test_needs_two_runs_above_the_threshold(self):
        hits, pending = alerts.war_odds_crossings([region('taiwan', 31.0)], {}, NOW)
        self.assertEqual(hits, []); self.assertIn('taiwan', pending)
        hits, pending = alerts.war_odds_crossings([region('taiwan', 33.0)], {'war_odds_pending': pending}, NOW)
        self.assertEqual([r['key'] for r in hits], ['taiwan'])

    def test_drop_cancels_and_missing_keeps_pending(self):
        pending = {'taiwan': {'since': NOW.isoformat(), 'prob': 30}}
        self.assertEqual(alerts.war_odds_crossings([region('taiwan', 24.9)], {'war_odds_pending': pending}, NOW), ([], {}))
        hits, kept = alerts.war_odds_crossings([region('taiwan', None)], {'war_odds_pending': pending}, NOW)
        self.assertEqual((hits, kept), ([], pending))

    def test_cooldown_after_delivery(self):
        prev = {'war_odds_pending': {'taiwan': {'prob': 30}}, 'war_odds_alerted': {'taiwan': (NOW - timedelta(hours=3)).isoformat()}}
        self.assertEqual(alerts.war_odds_crossings([region('taiwan', 40)], prev, NOW), ([], {}))
        prev['war_odds_alerted']['taiwan'] = (NOW - timedelta(hours=25)).isoformat()
        self.assertEqual(len(alerts.war_odds_crossings([region('taiwan', 40)], prev, NOW)[0]), 1)

    def test_message_names_market_and_disclaimer(self):
        text = alerts.build_war_odds_alert([region('taiwan', 32.4)])
        self.assertIn('32%', text); self.assertIn('中國會在 2027 年前入侵台灣嗎？', text)
        self.assertIn('截止 2028-01-01', text); self.assertIn('不是本站判斷', text)


class WarOddsDeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def test_owner_only_and_cooldown_recorded_only_when_delivered(self):
        data = {'score': {'alert_level': 'NORMAL'}, 'regions': [region('taiwan', 35.0)]}
        prev = {'war_odds_pending': {'taiwan': {'prob': 30}}, 'bucket': 10**9, 'delivery_version': 1}
        calls = []
        async def fake_send(messages, level='NORMAL', tg_chats=None, completed=None, pacer=None, discord=True):
            calls.append((messages, tg_chats, discord))
            return {'tg': True} if messages and '開戰機率' in messages[0] else {}
        with patch.object(alerts, '_send_all', fake_send), patch.object(alerts, 'build_digest', lambda d: 'digest'):
            out = await alerts.run_notifications(data, prev)
        odds = [c for c in calls if c[0] and '開戰機率' in c[0][0]]
        self.assertEqual(len(odds), 1)
        self.assertEqual((odds[0][1], odds[0][2]), ([alerts.TELEGRAM_CHAT_ID], False))
        self.assertIn('taiwan', out['war_odds_alerted']); self.assertNotIn('taiwan', out['war_odds_pending'])


if __name__ == '__main__':
    unittest.main()
