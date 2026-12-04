import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import collection_watchdog as wd

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def ago(**kw):
    return (NOW - timedelta(**kw)).isoformat()


class DecideTests(unittest.TestCase):
    def test_fresh_data_does_nothing(self):
        self.assertEqual(wd.decide(NOW, ago(hours=2, minutes=40), {})[:2], (False, False))

    def test_stale_data_dispatches_and_alerts_once(self):
        self.assertEqual(wd.decide(NOW, ago(hours=3, minutes=5), {})[:2], (True, True))
        recent = {'last_dispatch_at': ago(minutes=60), 'last_alert_at': ago(minutes=60)}
        self.assertEqual(wd.decide(NOW, ago(hours=4), recent)[:2], (False, False))      # spacing, no repeat
        later = {'last_dispatch_at': ago(hours=2), 'last_alert_at': ago(hours=2)}
        self.assertEqual(wd.decide(NOW, ago(hours=5), later)[:2], (True, False))       # retry, alert only every 12 h
        old = {'last_dispatch_at': ago(hours=2), 'last_alert_at': ago(hours=13)}
        self.assertEqual(wd.decide(NOW, ago(hours=5), old)[:2], (True, True))

    def test_unknown_snapshot_time_does_nothing(self):
        self.assertEqual(wd.decide(NOW, None, {}), (False, False, None))
        self.assertEqual(wd.decide(NOW, 'not a time', {}), (False, False, None))


class MainTests(unittest.TestCase):
    def run_main(self, updated_at, state=None, env=None, fail_dispatch=False):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            data, st = Path(d) / 'data.json', Path(d) / 'watchdog.json'
            data.write_text(json.dumps({'updated_at': updated_at}))
            if state is not None:
                st.write_text(json.dumps(state))
            def post(url, payload, headers):
                calls.append((url, payload))
                if fail_dispatch and 'api.github.com' in url:
                    raise OSError('boom')
                return 204
            environ = {'GITHUB_REPOSITORY': 'o/r', 'GH_TOKEN': 'ghs_SECRET', 'TELEGRAM_BOT_TOKEN': 'b',
                       'TELEGRAM_CHAT_ID': 'c', **(env or {})}
            with patch.object(wd, 'DATA', data), patch.object(wd, 'STATE', st), patch.object(wd, '_post', post), \
                    patch.dict('os.environ', environ, clear=False):
                wd.main()
            saved = json.loads(st.read_text()) if st.exists() else None
        return calls, saved

    def test_stale_dispatches_update_and_alerts_owner(self):
        calls, saved = self.run_main((datetime.now(timezone.utc) - timedelta(hours=4)).isoformat())
        self.assertTrue(calls[0][0].endswith('/repos/o/r/actions/workflows/update-data.yml/dispatches'))
        self.assertEqual(calls[0][1], {'ref': 'main'})
        self.assertIn('api.telegram.org', calls[1][0]); self.assertIn('cron-job.org', calls[1][1]['text'])
        self.assertIn('last_dispatch_at', saved); self.assertIn('last_alert_at', saved)

    def test_fresh_writes_nothing_and_quiet_skips_alert(self):
        calls, saved = self.run_main(datetime.now(timezone.utc).isoformat())
        self.assertEqual((calls, saved), ([], None))
        calls, saved = self.run_main((datetime.now(timezone.utc) - timedelta(hours=4)).isoformat(),
                                     env={'WARHUB_NO_NOTIFY': '1'})
        self.assertEqual(len(calls), 1); self.assertNotIn('last_alert_at', saved)

    def test_failed_dispatch_keeps_state_and_hides_token(self):
        import io, contextlib
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            calls, saved = self.run_main((datetime.now(timezone.utc) - timedelta(hours=4)).isoformat(), fail_dispatch=True)
        self.assertIsNone(saved)
        self.assertNotIn('ghs_SECRET', out.getvalue())


if __name__ == '__main__':
    unittest.main()


class PizzaSourceTests(unittest.TestCase):
    def test_alert_new_issue_once_then_every_12_hours(self):
        issue = {'kind': 'error', 'since': ago(hours=5), 'detail': 'empty', 'errors_in_row': 2}
        alert, key = wd.pizza_decide(NOW, issue, {})
        self.assertTrue(alert)
        self.assertFalse(wd.pizza_decide(NOW, issue, {'pizza_alert_key': key, 'pizza_alert_at': ago(hours=2)})[0])
        self.assertTrue(wd.pizza_decide(NOW, issue, {'pizza_alert_key': key, 'pizza_alert_at': ago(hours=13)})[0])
        self.assertTrue(wd.pizza_decide(NOW, {'kind': 'stale', 'since': ago(hours=27)},
                                        {'pizza_alert_key': key, 'pizza_alert_at': ago(hours=1)})[0])   # new kind: at once
        self.assertEqual(wd.pizza_decide(NOW, None, {'pizza_alert_key': key}), (False, None))

    def test_message_is_plain_and_has_no_secrets(self):
        text = wd.pizza_text({'kind': 'error', 'errors_in_row': 3, 'detail': 'empty'})
        self.assertIn('3 次', text); self.assertIn('last_log', text)

    def test_check_sends_alerts_and_credit_warning_once_per_month(self):
        sent = []
        snap = {'pizza_summary': {'source_issue': {'kind': 'stale', 'since': ago(hours=30)}}}
        state = {}
        with patch.object(wd, '_send', lambda t: sent.append(t) or True), \
                patch.object(wd, 'apify_usage', lambda token: (4.2, 5.0)), patch.dict('os.environ', {'APIFY_TOKEN': 'x'}):
            self.assertTrue(wd.check_pizza(NOW, snap, state))
            self.assertEqual(len(sent), 2)                                   # pizza issue + credit at 84%
            self.assertEqual(state['apify_usage']['used_usd'], 4.2)
            later = NOW + timedelta(hours=21)
            wd.check_pizza(later, {}, state)                                 # issue gone, credit checked again
            self.assertEqual(len(sent), 2)                                   # no repeat warning this month
            self.assertNotIn('pizza_alert_key', state)

    def test_unreadable_usage_is_not_a_warning(self):
        sent = []
        with patch.object(wd, '_send', lambda t: sent.append(t) or True), \
                patch.object(wd, 'apify_usage', lambda token: None), patch.dict('os.environ', {'APIFY_TOKEN': 'x'}):
            wd.check_pizza(NOW, {}, {})
        self.assertEqual(sent, [])
