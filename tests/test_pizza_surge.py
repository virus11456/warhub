import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import alerts

NOW = datetime(2026, 12, 1, 23, 0, tzinfo=timezone.utc)


def shop(name, busyness, status='normal', usual=40, pct=None, magnitude=None):
    return {'name': name, 'busyness': busyness, 'status': status, 'usual_now': usual,
            'percentage_of_usual': pct, 'spike_magnitude': magnitude}


HOT = [shop('A', 90, 'busy', 40, 225), shop('B', 95, 'spike', 30, 317, 'HIGH'), shop('C', 20, 'quiet', 40, 50)]


class SurgeRuleTests(unittest.TestCase):
    def test_first_run_records_pending_second_run_alerts(self):
        hot, pending = alerts.pizza_surge(HOT, {}, NOW)
        self.assertIsNone(hot)
        self.assertEqual(pending['shops'], ['A', 'B'])
        hot, _ = alerts.pizza_surge(HOT, {'pizza_pending': pending}, NOW + timedelta(hours=2))
        self.assertEqual([s['name'] for s in hot], ['A', 'B'])

    def test_one_busy_shop_is_not_a_surge_but_one_extreme_is(self):
        one = [shop('A', 90, 'busy', 40, 225), shop('C', 20)]
        self.assertEqual(alerts.pizza_surge(one, {'pizza_pending': {'since': 'x'}}, NOW), (None, None))
        extreme = [shop('A', 100, 'spike', 20, 500, 'EXTREME')]
        self.assertEqual(len(alerts.pizza_surge(extreme, {'pizza_pending': {'since': 'x'}}, NOW)[0]), 1)

    def test_no_live_values_keeps_pending_and_falling_back_cancels(self):
        pending = {'since': 'x', 'shops': ['A']}
        missing = [shop('A', None, 'baseline_only'), shop('B', None, 'closed')]
        self.assertEqual(alerts.pizza_surge(missing, {'pizza_pending': pending}, NOW), (None, pending))
        calm = [shop('A', 30), shop('B', 25)]
        self.assertEqual(alerts.pizza_surge(calm, {'pizza_pending': pending}, NOW), (None, None))

    def test_cooldown(self):
        state = {'pizza_pending': {'since': 'x'}, 'pizza_alerted': (NOW - timedelta(hours=3)).isoformat()}
        self.assertEqual(alerts.pizza_surge(HOT, state, NOW), (None, None))
        state['pizza_alerted'] = (NOW - timedelta(hours=7)).isoformat()
        self.assertIsNotNone(alerts.pizza_surge(HOT, state, NOW)[0])

    def test_message_lists_live_and_usual_and_says_not_evidence(self):
        msg = alerts.build_pizza_alert(HOT[:2], {'bars': {'available': True, 'avg_delta': -18.4, 'open_count': 3, 'total': 4}})
        self.assertIn('B：🔴爆量 現在 95%／平常 30%（317%）', msg)
        self.assertIn('A：🟠偏忙 現在 90%', msg)
        self.assertLess(msg.index('B：'), msg.index('A：'))
        self.assertIn('附近酒吧：比平常 -18 個百分點（3/4 家有即時值）', msg)
        self.assertIn('不是軍事行動證據', msg)


class SurgeDeliveryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.multiple(alerts, TELEGRAM_BOT_TOKEN='fake-token', TELEGRAM_CHAT_ID='private',
                             TELEGRAM_CHANNEL_ID='channel', TELEGRAM_CHANNEL_SCOPE='all', DISCORD_WEBHOOK='',
                             ALERT_PIZZA=True)
        env.start(); self.addCleanup(env.stop)
        self.data = {'score': {'alert_level': 'LOW'}, 'firms': {}, 'pizza': HOT}

    async def test_confirmed_alert_goes_only_to_owner_and_failure_retries(self):
        sender = AsyncMock(return_value={'tg': True})
        with patch.object(alerts, '_send_all', sender):
            state = await alerts.run_notifications(self.data, {'pizza_pending': {'since': 'x', 'shops': ['A', 'B']}})
        call = next(c for c in sender.call_args_list if c.args[0] and '披薩人流異常' in c.args[0][0])
        self.assertEqual((call.kwargs['tg_chats'], call.kwargs['discord']), (['private'], False))
        self.assertIsNone(state['pizza_pending']); self.assertIsNotNone(state['pizza_alerted'])
        failing = AsyncMock(return_value={'tg': False})
        with patch.object(alerts, '_send_all', failing):
            state = await alerts.run_notifications(self.data, {'pizza_pending': {'since': 'x', 'shops': ['A', 'B']}})
        self.assertIsNotNone(state['pizza_pending']); self.assertIsNone(state.get('pizza_alerted'))

    async def test_first_run_sends_nothing(self):
        sender = AsyncMock(return_value={'tg': True})
        with patch.object(alerts, '_send_all', sender):
            state = await alerts.run_notifications(self.data, {})
        self.assertFalse(any(c.args[0] and '披薩人流異常' in c.args[0][0] for c in sender.call_args_list))
        self.assertEqual(state['pizza_pending']['shops'], ['A', 'B'])


if __name__ == '__main__':
    unittest.main()
