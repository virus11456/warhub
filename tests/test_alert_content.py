import copy
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import alerts


class ContentTests(unittest.TestCase):
    def test_missing_and_invalid_scores_are_not_zero_or_exceptions(self):
        for value in (None, True, '0', float('nan'), float('inf'), -1, 101):
            self.assertEqual(alerts._fmt_score(value), '資料不足')
        self.assertEqual(alerts._fmt_score(0), '0.0')
        for value in (None, True, '0', float('nan'), -1, 1.01):
            self.assertEqual(alerts._fmt_coverage(value), '資料不足')
        self.assertEqual(alerts._fmt_coverage(0), '0%')
        self.assertEqual(alerts._fmt_coverage(0.6), '60%')

    def test_partial_aviation_preserves_zero_and_marks_missing(self):
        text = alerts._fmt_aviation({'summary': {'uav': 0, 'total': 8}})
        self.assertIn('無人機 0', text)
        self.assertIn('加油機 缺資料', text)
        self.assertIn('部分資料', text)
        self.assertIn('可見總數 8', text)
        self.assertIn('ADS-B 覆蓋不完整', text)
        self.assertNotIn('全球軍機', text)

    def test_stale_or_failed_aviation_is_not_current_zero(self):
        for source, health, label in [({'stale': True}, {}, '資料過期'),
                                    ({'error': 'failed'}, {}, '資料不可用'),
                                    ({}, {'status': 'stale'}, '資料過期')]:
            text = alerts._fmt_aviation({**source, 'summary': {'total': 0}}, health)
            self.assertIn(label, text)
            self.assertNotIn('總數 0', text)

    def test_empty_and_unknown_pizza_never_claim_no_anomaly(self):
        for shops in (None, [], [{'is_open': None, 'busyness': None, 'status': 'unavailable'}]):
            text = alerts._fmt_pizza_shops(shops)
            self.assertNotIn('未見偏忙', text)
            self.assertNotIn('無店家爆量', text)
            self.assertNotIn('忙碌度 0%', text)

    def test_pizza_separates_closed_missing_stale_and_live_zero(self):
        shops = [{'is_open': False}, {'is_open': None},
                 {'is_open': True, 'busyness': 99, 'status': 'spike', 'stale': True},
                 {'is_open': True, 'busyness': 0, 'status': 'quiet'}]
        text = alerts._fmt_pizza_shops(shops)
        self.assertIn('有效即時人流 1/4', text)
        self.assertIn('已知未營業 1', text)
        self.assertIn('缺值或過期 2', text)
        self.assertIn('有效樣本未見', text)
        self.assertNotIn('99%', text)

    def test_firms_zero_stale_error_and_partial_are_distinct(self):
        self.assertIn('0 處', alerts._fmt_firms({'conflict_total': 0}))
        for source, label in [({}, '資料不足'), ({'conflict_total': 0, 'stale': True}, '資料過期'),
                              ({'conflict_total': 0, 'error': 'failed'}, '資料不可用')]:
            text = alerts._fmt_firms(source)
            self.assertIn(label, text)
            self.assertNotIn('0 處', text)
        self.assertIn('部分資料', alerts._fmt_firms({'conflict_total': 5, 'partial': True}))

    def test_digest_keeps_input_and_original_timestamp(self):
        data = {'updated_at': '2026-09-14T13:23:24Z', 'score': {'coverage': None},
                'aviation': {'summary': {'total': 0}}, 'source_health': {'aviation': {'status': 'stale'}}}
        original = copy.deepcopy(data)
        text = alerts.build_digest(data)
        self.assertIn('2026-09-14T13:23:24Z', text)
        self.assertIn('WPI 有效權重：資料不足', text)
        self.assertIn('資料過期', text)
        self.assertEqual(data, original)

    def test_hot_shop_requires_live_value_and_does_not_fabricate_baseline(self):
        text = alerts._fmt_pizza_shops([
            {'name': 'valid', 'is_open': True, 'status': 'busy', 'busyness': 80},
            {'name': 'missing', 'is_open': True, 'status': 'spike', 'busyness': None}])
        self.assertIn('valid', text)
        self.assertIn('80%', text)
        self.assertIn('缺平時比較值', text)
        self.assertNotIn('missing', text)
        self.assertNotIn('平時 0%', text)

    def test_region_observations_keep_partial_zero_and_stale_distinct(self):
        data = {'regions': [{'key': 'taiwan', 'name': '台海', 'score': None,
                             'level': 'INSUFFICIENT_DATA', 'factors': {'poly': 0}}],
                'notams': {'taiwan': {'stale': True, 'total': 99, 'latest_attempt': {
                    'partial': True, 'sample_count': 40, 'reported_count': 608}}},
                'gdelt': {'taiwan': {'stale': True}}}
        original = copy.deepcopy(data)
        text = alerts.build_digest(data)
        self.assertIn('市場有資料', text)
        self.assertIn('公告部分樣本 40/608', text)
        self.assertIn('新聞強度過期', text)
        self.assertNotIn('INSUFFICIENT_DATA', text)
        self.assertNotIn('99', text)
        self.assertEqual(data, original)
        data['notams']['taiwan'] = {'complete': True, 'available': True, 'total': 0}
        self.assertIn('公告查詢 0 筆', alerts.build_digest(data))
        data['notams']['taiwan']['stale'] = True
        self.assertIn('公告過期', alerts.build_digest(data))
        data['regions'][0]['factors'].update(gdelt=0, gdelt_source='events')
        text = alerts.build_digest(data)
        self.assertIn('新聞強度有資料（事件檔備援）', text)
        self.assertNotIn('新聞強度過期', text)
        data['notams'] = {}
        data['regions'][0]['factors'] = {}
        self.assertIn('公告缺資料', alerts.build_digest(data))
        self.assertIn('市場缺可用題目', alerts.build_digest(data))


class DigestMatchesSiteTests(unittest.TestCase):
    def test_scored_region_shows_level_week_range_volume_and_headline(self):
        from datetime import datetime, timezone
        data = {'updated_at': '2026-10-29T16:23:00+00:00',
                'regions': [{'key': 'korea', 'name': '朝鮮半島', 'score': 62.5, 'level': 'HIGH',
                             'factors': {'no_market': True, 'gdelt': 100, 'gdelt_source': 'events', 'gdelt_delta': 1116.3},
                             'headline': {'title': '北韓發射約十二枚彈道導彈'}}],
                'notams': {'korea': {'complete': True, 'available': True, 'total': 2}}}
        history = [{'ts': '2026-10-29T02:00+00:00', 'regions': {'korea': 99}},      # before the rescale: ignored
                   {'ts': '2026-10-29T09:00+00:00', 'regions': {'korea': 44.3}},
                   {'ts': '2026-10-29T14:00+00:00', 'regions': {'korea': 62.5}}]
        text = alerts._fmt_regions(data['regions'], data, history)
        self.assertIn('朝鮮半島 62（高度風險） · 7 天 44–62（無市場題目）', text)
        self.assertIn('新聞量約為平常的 12 倍', text)
        self.assertIn('📰 北韓發射約十二枚彈道導彈', text)
        self.assertNotIn('公告查詢', text)

    def test_pizza_without_live_gives_usual_average(self):
        shops = [{'name': 'a', 'busyness': None, 'is_open': None, 'usual_now': 70},
                 {'name': 'b', 'busyness': None, 'is_open': None, 'usual_now': 30},
                 {'name': 'c', 'busyness': None, 'is_open': None, 'usual_now': None}]
        text = alerts._fmt_pizza_shops(shops, {'status': 'partial'})
        self.assertIn('無即時人流 · 平常這時段約 50%（2 家平均，不是即時值）', text)

    def test_news_one_per_region_chinese_first_without_opinion_or_labels(self):
        news = [{'region': 'ukraine', 'topic': '俄烏', 'title': 'Opinion | the catch', 'ts': '3'},
                {'region': 'ukraine', 'topic': '俄烏', 'title_zh': '俄烏戰爭', 'ts': '4'},
                {'region': 'ukraine', 'topic': '俄烏', 'title_zh': '赫爾松停火進入第三天', 'ts': '1'},
                {'region': 'ukraine', 'topic': '俄烏', 'title_zh': '基輔附近遭到無人機攻擊', 'ts': '0'},
                {'region': 'korea', 'topic': '朝鮮', 'title': 'North Korea fires missiles into the sea', 'ts': '2'}]
        lines = alerts._fmt_news(news).splitlines()
        self.assertEqual(lines, ['  • [俄烏] 赫爾松停火進入第三天', '  • [朝鮮] North Korea fires missiles into the sea'])


class DigestOrderAndWarTagTests(unittest.TestCase):
    def test_hot_wars_read_from_the_site(self):
        wars = alerts.hot_wars()
        self.assertEqual(wars.get('ukraine'), 'war')
        self.assertTrue(all(v in ('war', 'ceasefire', 'strike') for v in wars.values()))
        import tempfile, pathlib
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d) / 'index.html'
            p.write_text("const HOT_WARS = {\n  taiwan: { kind: 'ceasefire', since: 'x' },\n};\n", encoding='utf-8')
            self.assertEqual(alerts.hot_wars(p), {'taiwan': 'ceasefire'})
            self.assertEqual(alerts.hot_wars(pathlib.Path(d) / 'missing.html'), {})

    def test_regions_sorted_like_the_ranking_with_war_tag(self):
        from unittest.mock import patch
        regions = [{'key': 'taiwan', 'name': '台海', 'score': 33, 'level': 'ELEVATED', 'factors': {'poly': 5, 'gdelt': 40}},
                   {'key': 'korea', 'name': '朝鮮', 'score': None, 'level': 'INSUFFICIENT_DATA', 'factors': {}},
                   {'key': 'ukraine', 'name': '俄烏', 'score': 51, 'level': 'HIGH', 'factors': {'poly': 50, 'gdelt': 40}}]
        with patch.object(alerts, 'hot_wars', lambda: {'ukraine': 'war'}):
            text = alerts._fmt_regions(regions, {}, [])
        self.assertLess(text.index('俄烏'), text.index('台海'))
        self.assertLess(text.index('台海'), text.index('朝鮮'))
        self.assertIn('俄烏 ⚔熱戰中 51', text)
        self.assertNotIn('台海 ⚔', text)

    def test_all_shops_closed_says_so(self):
        shops = [{'name': n, 'is_open': False, 'status': 'closed', 'usual_now': 0} for n in 'ABC']
        self.assertEqual(alerts._fmt_pizza_shops(shops), '   3 家都已打烊（依營業時間），目前沒有即時人流')

    def test_after_hours_shop_is_listed_as_hot(self):
        shops = [{'name': 'A', 'is_open': True, 'status': 'after_hours', 'busyness': 45, 'usual_now': None},
                 {'name': 'B', 'is_open': False, 'status': 'closed'}]
        self.assertIn('🌙打烊時間仍有人流 A', alerts._fmt_pizza_shops(shops))
