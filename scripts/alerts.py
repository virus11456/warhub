"""
WARHUBS - 推播通知系統
透過 Telegram Bot（與 Discord Webhook）推送：
  1) 資料更新後觀測回報（DIGEST_EVERY_HOURS 為去重時段，非獨立定時器）
  2) 監測區熱異常像元激增；實驗 WPI 與披薩不觸發戰情警報
由 fetch_data.py 在每次資料更新後呼叫。跨 run 的狀態（上次回報時段、
上次異常旗標）存在 data.json 的 "_notify" 欄位，由呼叫端讀出上一份傳入、
再把新狀態寫回，因為 GitHub Actions 每次都是全新 process。
"""

import asyncio
import math
import time
import hashlib
import json
import re
import aiohttp
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path


TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")
DISCORD_WEBHOOK    = os.environ.get("DISCORD_WEBHOOK_URL", "")
# 公開頻道（任何人可免費加入收通知）；bot 須為該頻道管理員
TELEGRAM_CHANNEL_ID = os.environ.get("TELEGRAM_CHANNEL_ID") or "@warhubss"
# 公開頻道推播範圍：all＝定時摘要＋異常警報（頻道有規律內容不會像死掉）；alerts＝只推異常
TELEGRAM_CHANNEL_SCOPE = (os.environ.get("TELEGRAM_CHANNEL_SCOPE") or "all").strip().lower()

# ── 可由 GitHub Variables 覆寫的設定（未設定則用預設）────────────
def _int(name, default):
    try:
        return int(os.environ.get(name, "") or default)
    except ValueError:
        return default

def _on(name, default=True):
    v = os.environ.get(name, "")
    if v == "":
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")

DIGEST_EVERY_HOURS  = max(1, _int("DIGEST_EVERY_HOURS", 1))   # 摘要去重時段（小時）
ALERT_ESCALATION    = _on("ALERT_ESCALATION", True)          # 等級升高
ALERT_PIZZA         = _on("ALERT_PIZZA", True)               # 披薩店連續兩輪偏忙／爆量（只送站長）
ALERT_HOTSPOT       = _on("ALERT_HOTSPOT", True)             # 火點激增
PIZZA_SURGE_COOLDOWN_HOURS = max(1, _int("PIZZA_SURGE_COOLDOWN_HOURS", 6))
ALERT_REGION_JUMP   = _on("ALERT_REGION_JUMP", True)         # 地區一輪內跳升兩級以上到 HIGH+（只送站長）
ALERT_WAR_ODDS      = _on("ALERT_WAR_ODDS", True)            # 地區預測市場開戰機率升到門檻以上（只送站長）
ALERT_REGION_WATCH  = _on("ALERT_REGION_WATCH", True)        # 地區清單建議（新增／移除，只送站長）
REGION_WATCH_COOLDOWN_DAYS = 14
WAR_ODDS_ALERT_MIN  = 25                                     # 與網站「開戰機率」標籤同一門檻（index.html WAR_ODDS_TAG_MIN）
WAR_ODDS_COOLDOWN_HOURS = max(1, _int("WAR_ODDS_COOLDOWN_HOURS", 24))
REGION_JUMP_COOLDOWN_HOURS = max(1, _int("REGION_JUMP_COOLDOWN_HOURS", 6))
REGION_ORDER = ["WATCH", "ELEVATED", "HIGH", "CRITICAL"]
HOTSPOT_SURGE_RATIO = float(os.environ.get("HOTSPOT_SURGE_RATIO", "") or 1.4)
HOTSPOT_SURGE_MIN   = _int("HOTSPOT_SURGE_MIN", 12)          # 至少幾處才視為激增
ALERT_SOURCE_OUTAGE = _on("ALERT_SOURCE_OUTAGE", True)       # 資料來源中斷（只送站長個人）
SOURCE_OUTAGE_HOURS = max(1, _int("SOURCE_OUTAGE_HOURS", 6))  # 連續中斷多久才通知
# 站長在意的主要來源（source_health 鍵）；酒吧非下班時段本來就不查，不列入
WATCHED_SOURCES = ("pizza", "gdelt", "notams", "polymarket", "aviation", "firms", "news", "tw_news")

LEVEL_EMOJI = {"NORMAL": "🟢", "ELEVATED": "🟡", "HIGH": "🟠", "CRITICAL": "🔴"}
LEVEL_ORDER = ["LOW", "MODERATE", "ELEVATED", "HIGH", "CRITICAL"]
SITE = "https://warhubs.com"


# ─── 訊息組裝 ──────────────────────────────────────────────
def _valid_number(value, maximum=None):
    return (type(value) in (int, float) and math.isfinite(value) and value >= 0
            and (maximum is None or value <= maximum))


def _fmt_score(value):
    return f"{value:.1f}" if _valid_number(value, 100) else "資料不足"


def _fmt_coverage(value):
    return f"{value * 100:.0f}%" if _valid_number(value, 1) else "資料不足"


def _source_problem(source, health=None):
    health = health or {}
    if source.get("error") or source.get("available") is False or health.get("status") == "unavailable":
        return "資料不可用"
    if source.get("stale") or health.get("status") == "stale":
        return "資料過期（沿用舊觀測）"
    return None


def _fmt_count(value):
    return str(int(value)) if _valid_number(value) and float(value).is_integer() else "缺資料"


REGION_ZH = {"CRITICAL": "觀察指數高", "HIGH": "高度風險", "ELEVATED": "風險升高", "WATCH": "觀察中"}
# 無市場地區 2026-10-29 07:20 UTC 起改為「高於平常幅度」計分，之前的歷史點不同算法（與網站 regionSpark 一致）
NO_MARKET_RESCALED_AT = datetime(2026, 10, 29, 7, 20, tzinfo=timezone.utc)
HISTORY_FILE = Path(__file__).resolve().parent.parent / "data" / "history.json"


def _load_history():
    try:
        rows = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def _region_week_range(history, key, end, no_market=False):
    """7 天內有效分數的 (低, 高)；不足 2 點回傳 None。"""
    if end is None:
        return None
    vals = []
    for h in history or []:
        at = _iso(h.get("ts")) if isinstance(h, dict) else None
        v = (h.get("regions") or {}).get(key) if isinstance(h, dict) else None
        if at and end - timedelta(days=7) <= at <= end and _valid_number(v, 100) \
                and not (no_market and at < NO_MARKET_RESCALED_AT):
            vals.append(v)
    return (min(vals), max(vals)) if len(vals) >= 2 else None


def hot_wars(path=None):
    """{region key: 'war'|'ceasefire'|'strike'} from the site's HOT_WARS list in index.html (single source of truth,
    maintained by hand / the weekly war-status check); {} when the file or list cannot be read."""
    try:
        text = Path(path or Path(__file__).resolve().parent.parent / "index.html").read_text(encoding="utf-8")
        block = re.search(r"const HOT_WARS = \{(.*?)\n\};", text, re.S)
        return dict(re.findall(r"^\s*(\w+):\s*\{\s*kind:\s*'(war|ceasefire|strike)'", block.group(1), re.M)) if block else {}
    except (OSError, AttributeError):
        return {}


def _fmt_regions(regions, data=None, history=None):
    """有分數的地區寫等級、分數、7 天高低與主要新聞（與網站一致）；資料問題另外註明。
    沒有分數的地區列出各來源狀態，不把缺分數說成缺觀測。"""
    data = data or {}
    end = _iso(data.get("updated_at"))
    lines = []
    wars = hot_wars()
    # Same order as the site's ranking: scored regions by score (high first), unscored ones last.
    ordered = sorted((r for r in (regions or []) if isinstance(r, dict)),
                     key=lambda r: -(r['score'] if _valid_number(r.get('score'), 100) else -1))
    for r in ordered:
        key = r.get('key')
        factors = r.get('factors') or {}
        parts = []
        parts.append('市場有資料' if _valid_number(factors.get('poly'), 100) else '市場缺可用題目')
        nt = (data.get('notams') or {}).get(key) or {}
        attempt = nt.get('latest_attempt') or nt
        count = _fmt_count(attempt.get('sample_count'))
        total = _fmt_count(attempt.get('reported_count'))
        if attempt.get('partial') and count != '缺資料':
            parts.append(f'公告部分樣本 {count}/{total}')
        elif nt.get('stale'):
            parts.append('公告過期')
        elif nt.get('complete') is True and nt.get('available') is True:
            parts.append(f"公告查詢 {_fmt_count(nt.get('total'))} 筆")
        else:
            parts.append('公告缺資料')
        g = (data.get('gdelt') or {}).get(key) or {}
        if factors.get('gdelt_source') == 'events' and _valid_number(factors.get('gdelt'), 100):
            parts.append('新聞強度有資料（事件檔備援）')
        else:
            parts.append('新聞強度過期' if g.get('stale') else
                         ('新聞強度有資料' if _valid_number(factors.get('gdelt'), 100) else '新聞強度缺資料'))
        score, level = r.get('score'), r.get('level')
        if _valid_number(score, 100) and level in REGION_ZH:
            ok = ('市場有資料', '市場缺可用題目', '新聞強度有資料', '新聞強度有資料（事件檔備援）')
            problems = [p for p in parts if p not in ok and not p.startswith('公告查詢')]
            if factors.get('no_market'):
                problems.insert(0, '無市場題目')
            week = _region_week_range(history, key, end, bool(factors.get('no_market')))
            tag = {'war': ' ⚔熱戰中', 'ceasefire': ' 停火中', 'strike': ' 被空襲'}.get(wars.get(key), '')
            line = f"  • {r.get('name', '?')}{tag} {round(score)}（{REGION_ZH[level]}）"
            line += f" · 7 天 {round(week[0])}–{round(week[1])}" if week else ""
            line += f"（{'；'.join(problems)}）" if problems else ""
            delta = factors.get('gdelt_delta')
            if _valid_number(delta) and delta >= 100:
                line += f"\n    新聞量約為平常的 {round(1 + delta / 100)} 倍"
            head = (r.get('headline') or {}).get('title')
            if head:
                line += f"\n    📰 {head if len(head) <= 60 else head[:59] + '…'}"
            lines.append(line)
        else:
            lines.append(f"  • {r.get('name', '?')}：" + '；'.join(parts))
    return '\n'.join(lines) or '  （尚無地區觀測）'


_NEWS_SKIP = re.compile(r"^\s*(?:opinion|editorial|analysis|commentary|letters?|op-ed)\b|社論|評論|觀點|投書|致編輯信|讀者來函", re.I)


def _fmt_news(news, n=3):
    """每個地區最多一則；中文標題優先，略過評論文章與太短的標籤式標題（例：只有「俄烏戰爭」）。"""
    lines, seen = [], set()
    items = [a for a in news or [] if isinstance(a, dict) and not a.get("stale")]
    items.sort(key=lambda a: (bool(a.get("title_zh")), str(a.get("ts") or "")), reverse=True)
    for a in items:
        title = (a.get("title_zh") or a.get("title") or "").strip()
        group = a.get("region") or a.get("topic") or title
        if len(title) < 6 or group in seen or any(_NEWS_SKIP.search(str(a.get(k) or "")) for k in ("title", "title_zh")):
            continue
        seen.add(group)
        lines.append(f"  • [{a.get('topic','')}] {title[:60]}")
        if len(lines) >= n:
            break
    return "\n".join(lines) or "  （無即時頭條）"


def _fmt_aviation(aviation, health=None):
    aviation = aviation or {}
    prefix = "✈️ 目前可見軍機（ADS-B 覆蓋不完整）："
    problem = _source_problem(aviation, health)
    if problem:
        return prefix + problem
    summary = aviation.get("summary") or {}
    counts = [_fmt_count(summary.get(k)) for k in ("uav", "tankers", "awacs", "c4isr", "total")]
    partial = "；部分資料" if "缺資料" in counts or aviation.get("partial") or (health or {}).get("status") == "partial" else ""
    return (prefix + f"無人機 {counts[0]}・加油機 {counts[1]}・預警機 {counts[2]}"
            f"・偵察機 {counts[3]}（可見總數 {counts[4]} 架{partial}）")


def _fmt_pizza_shops(shops, health=None):
    shops = [shop for shop in (shops or []) if isinstance(shop, dict)]
    if (health or {}).get("status") == "not_configured":
        return "   店家人流：尚未在 BestTime 建檔，暫無資料"
    problem = _source_problem({}, health)
    if problem:
        return "   店家人流：" + problem
    if not shops:
        return "   店家人流：資料不足，無法判定是否異常"
    fresh = [shop for shop in shops if not _source_problem(shop)]
    live = [shop for shop in fresh if shop.get("is_open") is True
            and _valid_number(shop.get("busyness"), 100)
            and shop.get("status") in ("quiet", "normal", "busy", "spike", "after_hours")]
    closed = sum(shop.get("is_open") is False for shop in fresh)
    missing = len(shops) - len(live) - closed
    hot = [shop for shop in live if shop.get("status") in ("spike", "busy", "after_hours")]
    summary = f"   有效即時人流 {len(live)}/{len(shops)} 家；已知未營業 {closed} 家；缺值或過期 {missing} 家"
    if not live and closed == len(shops):
        return f"   {closed} 家都已打烊（依營業時間），目前沒有即時人流"
    if not live:
        # 沒有即時值時，至少給平常這時段的人潮（資料時間的華府小時；與網站一致，明確標示不是即時）
        usual = [shop["usual_now"] for shop in shops if _valid_number(shop.get("usual_now"), 100)]
        if usual:
            closed_note = f"；已知未營業 {closed} 家" if closed else ""
            return f"   無即時人流 · 平常這時段約 {round(sum(usual) / len(usual))}%（{len(usual)} 家平均，不是即時值）{closed_note}"
    if not hot:
        return summary + ("；有效樣本未見偏忙／爆量" if live else "；無即時人流可供判斷")
    hot.sort(key=lambda shop: shop["busyness"], reverse=True)
    lines = [summary]
    for shop in hot[:6]:
        pct = shop.get("percentage_of_usual")
        tag = ("🔴爆量" if shop.get("status") == "spike" else "🌙打烊時間仍有人流" if shop.get("status") == "after_hours"
               else "🟠偏忙")
        extra = f"（達平時 {round(pct)}%）" if _valid_number(pct) else "（缺平時比較值）"
        lines.append(f"   {tag} {shop.get('name','?')}　忙碌度 {shop['busyness']:g}%{extra}")
    return "\n".join(lines)


def _fmt_firms(firms, health=None):
    firms = firms or {}
    problem = _source_problem(firms, health)
    count = _fmt_count(firms.get("conflict_total"))
    value = problem or (count + " 處" if count != "缺資料" else "資料不足")
    if not problem and (firms.get("partial") or (health or {}).get("status") == "partial"):
        value += "（部分資料）"
    return "🔥 監測區熱異常像元：" + value + "（NASA FIRMS 24h；不等於戰火）"


def build_digest(data: dict) -> str:
    score = data.get("score", {})
    emoji = "🧪" if score.get("experimental", True) else LEVEL_EMOJI.get(score.get("alert_level"), "⚠️")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    health = data.get("source_health") or {}
    return (
        f"🛰️ *WARHUBS 更新觀測回報*\n"
        f"{now}\n資料時間：{data.get('updated_at') or '未提供'}\n\n"
        f"{emoji} *WPI 實驗指數：{_fmt_score(score.get('combined_score'))} / 100*（不作戰情警戒）\n\n"
        f"🗺️ 地區觀測（人工權重，不是開戰機率）：\n{_fmt_regions(data.get('regions'), data, _load_history())}\n\n"
        f"🍕 人流實驗觀察：{_fmt_score(score.get('pizza_score')) if _valid_number(score.get('pizza_score'), 100) else '暫無有效即時指數'}\n"
        f"{_fmt_pizza_shops(data.get('pizza'), health.get('pizza'))}\n"
        f"{_fmt_aviation(data.get('aviation'), health.get('aviation'))}\n"
        f"{_fmt_firms(data.get('firms'), health.get('firms'))}\n\n"
        f"WPI 有效權重：{_fmt_coverage((data.get('score') or {}).get('coverage'))}（非全站資料完整率） · 未校準為開戰機率\n"
        f"🔗 {SITE}"
    ).strip()


def build_escalation(data: dict, old_level: str) -> str:
    score = data.get("score", {})
    new_level = score.get("alert_level")
    e = LEVEL_EMOJI.get(new_level, "⚠️")
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    return (
        f"{e} *WARHUBS 戰情警報：等級升高* {e}\n"
        f"{now}\n\n"
        f"⚠️ 等級 *{old_level} → {new_level}*\n"
        f"🎯 WPI 觀察指數：*{_fmt_score(score.get('combined_score'))} / 100*\n\n"
        f"🗺️ 地區觀測（非風險評級）：\n{_fmt_regions(data.get('regions'), data)}\n\n"
        f"📡 最新頭條：\n{_fmt_news(data.get('news'))}\n\n"
        f"WPI 有效權重：{_fmt_coverage((data.get('score') or {}).get('coverage'))}（非全站資料完整率） · 未校準為開戰機率\n"
        f"🔗 {SITE}"
    ).strip()


def pizza_hot_shops(shops) -> list | None:
    """Shops reading busy/spike against their usual hour on a live value; None when no shop has a live value
    (missing data must not cancel or confirm anything)."""
    live = [s for s in shops or [] if isinstance(s, dict) and _valid_number(s.get("busyness"), 100)]
    if not live:
        return None
    return [s for s in live if s.get("status") in ("busy", "spike", "after_hours")]


def pizza_surge(shops, prev_notify, now):
    """
    披薩店人流異常：兩家以上偏忙／爆量，或任一家 EXTREME，且連續兩輪成立才通知（一輪可能是午餐尖峰或一次團體訂位）。
    無任何即時值的輪次不取消也不確認待確認；回落就取消。同一事件 PIZZA_SURGE_COOLDOWN_HOURS 內不重複。
    回傳 (要通知的店家 or None, pending)。
    """
    pending = (prev_notify or {}).get("pizza_pending")
    hot = pizza_hot_shops(shops)
    if hot is None:
        return None, pending
    surge = len(hot) >= 2 or any((s.get("spike_magnitude") or "").upper() == "EXTREME" for s in hot)
    if not surge:
        return None, None
    last = _iso((prev_notify or {}).get("pizza_alerted"))
    if last is not None and now - last < timedelta(hours=PIZZA_SURGE_COOLDOWN_HOURS):
        return None, None
    if not pending:
        return None, {"since": now.isoformat(), "shops": [s.get("name") for s in hot]}
    return hot, pending


def build_pizza_alert(shops: list, data: dict) -> str:
    """Owner-only message: each hot shop with live vs usual, the bar context, and that this is not evidence."""
    now = datetime.now(timezone.utc).strftime("%H:%M UTC")
    lines = ["🍕 *WARHUBS 披薩人流異常（連續兩輪）*", now, ""]
    for s in sorted(shops, key=lambda x: x.get("percentage_of_usual") or 0, reverse=True)[:6]:
        tag = ("🔴爆量" if s.get("status") == "spike" else "🌙打烊時間仍有人流" if s.get("status") == "after_hours"
               else "🟠偏忙")
        usual = s.get("usual_now")
        lines.append(f"• {s.get('name', '?')}：{tag} 現在 {s['busyness']}%"
                     + (f"／平常 {usual}%（{s.get('percentage_of_usual')}%）" if _valid_number(usual, 100) else "／缺平時比較值")
                     + ("，已過營業時間 1 小時以上" if s.get("status") == "after_hours" else ""))
    bars = data.get("bars") or {}
    delta = bars.get("avg_delta")
    if bars.get("available") and isinstance(delta, (int, float)) and not isinstance(delta, bool) and math.isfinite(delta):
        lines += ["", f"🍺 附近酒吧：比平常 {bars['avg_delta']:+.0f} 個百分點（{bars.get('open_count')}/{bars.get('total')} 家有即時值）"]
    lines += ["", "人流變動不是軍事行動證據；天氣、球賽、假日都會影響。", f"🔗 {SITE}"]
    return "\n".join(lines).strip()


def build_hotspot_alert(data: dict, now_cnt: int, prev_cnt: int) -> str:
    now = datetime.now(timezone.utc).strftime("%H:%M UTC")
    return (
        f"🔥 *WARHUBS 異常：監測區熱異常像元激增*\n"
        f"{now}\n\n"
        f"NASA FIRMS 監測區熱異常像元：*{prev_cnt} → {now_cnt} 處*\n\n"
        f"🗺️ 地區觀測（非風險評級）：\n{_fmt_regions(data.get('regions'), data)}\n\n"
        f"WPI 有效權重：{_fmt_coverage((data.get('score') or {}).get('coverage'))}（非全站資料完整率） · 未校準為開戰機率\n"
        f"🔗 {SITE}"
    ).strip()


# ─── 發送 ──────────────────────────────────────────────────
class TelegramPacer:
    """Shared by alerts and digest; 429 cooldown survives the next scheduled run."""
    def __init__(self, retry_at=None):
        self.retry_at = (retry_at if isinstance(retry_at, (int, float))
                         and not isinstance(retry_at, bool) and math.isfinite(retry_at)
                         and retry_at > 0 else 0)
        self.next_send = 0
        self.blocked = False

    async def acquire(self):
        if self.blocked or time.time() < self.retry_at:
            print("ℹ️ Telegram 限流等待中，本輪略過")
            return False
        # Serialize all destinations conservatively, including group chats.
        delay = self.next_send - time.monotonic()
        if delay > 0:
            await asyncio.sleep(delay)
        self.next_send = time.monotonic() + 3.1
        return True

    def defer(self, body):
        params = body.get("parameters") if isinstance(body, dict) else None
        seconds = params.get("retry_after") if isinstance(params, dict) else None
        # A malformed 429 must also stop this batch; never retry immediately.
        if type(seconds) is not int or seconds <= 0:
            seconds = 60
        self.retry_at = max(self.retry_at, time.time() + seconds)
        self.blocked = True
        print("ℹ️ Telegram 已限流，保存等待期限供正常排程使用")


async def send_telegram(session, text, chat_id, pacer=None):
    if not (TELEGRAM_BOT_TOKEN and chat_id):
        return False
    pacer = pacer or TelegramPacer()
    if not await pacer.acquire():
        return False
    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    # Plain text: source titles and INSUFFICIENT_DATA must never become markup.
    payload = {"chat_id": chat_id, "text": text,
               "disable_web_page_preview": True}
    async with session.post(url, json=payload) as resp:
        try:
            body = await resp.json()
        except (ValueError, aiohttp.ClientError, TimeoutError):
            if resp.status == 429:
                pacer.defer(None)
            return False
        if resp.status == 429 or (isinstance(body, dict) and body.get("error_code") == 429):
            pacer.defer(body)
            return False
        ok = resp.status == 200 and isinstance(body, dict) and body.get("ok") is True
        print("✅ Telegram 推播成功" if ok else f"❌ Telegram 推播失敗 HTTP {resp.status}")
        return ok


async def send_discord(session, text, level="NORMAL"):
    if not DISCORD_WEBHOOK:
        return False
    color = {"NORMAL": 0x00ff88, "ELEVATED": 0xffaa00,
             "HIGH": 0xff6600, "CRITICAL": 0xff0000}.get(level, 0x00cfe8)
    payload = {"embeds": [{
        "description": text, "color": color,
        "footer": {"text": "WARHUBS 戰爭預測情報中心"},
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }]}
    async with session.post(DISCORD_WEBHOOK, json=payload) as resp:
        ok = resp.status in (200, 204)
        print("✅ Discord 推播成功" if ok else f"❌ Discord 推播失敗 HTTP {resp.status}")
        return ok


TAIPEI = timezone(timedelta(hours=8))


def _iso(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def source_outages(health: dict, prev_notify: dict, now: datetime) -> tuple[dict, list, list]:
    """
    依 source_health 追蹤主要來源連續中斷（unavailable／stale）。
    回傳 (down_since, 要通知中斷的來源, 要通知恢復的來源)；通知是否送達由呼叫端決定是否記帳。
    """
    prev_since = prev_notify.get("source_down_since") or {}
    alerted = prev_notify.get("source_alerted") or {}
    down_since, newly_down, recovered = {}, [], []
    for key in WATCHED_SOURCES:
        row = (health or {}).get(key)
        if not isinstance(row, dict):
            if key in prev_since:
                down_since[key] = prev_since[key]  # 本輪沒有該來源的健康資訊：不判斷，也不清除舊紀錄
            continue
        label = row.get("label") or key
        if row.get("status") in ("unavailable", "stale"):
            since = prev_since.get(key) if _iso(prev_since.get(key)) else now.isoformat()
            down_since[key] = since
            hours = (now - _iso(since)).total_seconds() / 3600
            if hours >= SOURCE_OUTAGE_HOURS and alerted.get(key) != since:
                newly_down.append({"key": key, "label": label, "since": since, "hours": hours,
                                   "note": row.get("note") or "", "observed_at": row.get("observed_at")})
        elif alerted.get(key):
            since = _iso(alerted[key])
            recovered.append({"key": key, "label": label,
                              "hours": (now - since).total_seconds() / 3600 if since else None})
    return down_since, newly_down, recovered


def build_outage_alert(newly_down: list, recovered: list) -> str:
    lines = []
    if newly_down:
        lines.append("⚠️ WARHUBS 資料來源中斷")
        for item in newly_down:
            note = f"（{item['note']}）" if item["note"] else ""
            last = _iso(item.get("observed_at"))
            seen = f"；最後觀測 {last.astimezone(TAIPEI):%m/%d %H:%M}（台北）" if last else ""
            lines.append(f"• {item['label']}：已約 {int(item['hours'])} 小時沒有有效資料{seen}{note}")
    if recovered:
        lines.append("✅ WARHUBS 資料來源恢復")
        for item in recovered:
            took = f"（中斷約 {int(item['hours'])} 小時）" if item["hours"] is not None else ""
            lines.append(f"• {item['label']}{took}")
    lines.append("此通知只送站長，不會發到公開頻道。")
    return "\n".join(lines)


def _airspace_confirms(region):
    """禁航公告同步升高：有關閉公告，或 NOTAM 相對分數 ≥ 75（約為平常的 1.5 倍）。"""
    f = (region or {}).get("factors") or {}
    return bool(f.get("notam_closure")) or (_valid_number(f.get("notam"), 100) and f["notam"] >= 75)


def region_jumps(regions, prev_notify, now):
    """
    地區等級跳升：本輪到 HIGH 或 CRITICAL、且比上一輪已知等級高兩級以上（如 觀察→HIGH）。
    防誤報：新聞強度只看 2 小時窗，一則大新聞就可能衝高，所以
      - 禁航公告同步升高（_airspace_confirms）→ 本輪立即通知；
      - 否則先記為待確認（region_pending），下一輪仍在 HIGH 以上才通知；回落就取消。
    INSUFFICIENT_DATA 不覆蓋已知等級、也不取消待確認；同一地區冷卻 REGION_JUMP_COOLDOWN_HOURS 小時。
    回傳 (jumps, levels, pending)。
    """
    prev_levels = dict((prev_notify or {}).get("region_levels") or {})
    alerted = (prev_notify or {}).get("region_alerted") or {}
    pending = dict((prev_notify or {}).get("region_pending") or {})
    levels, jumps = dict(prev_levels), []
    for r in regions or []:
        if isinstance(r, dict):  # alerts use this run's own score, not the 3-run median shown on the page
            r = {**r, "level": r.get("level_raw", r.get("level")), "score": r.get("score_raw", r.get("score"))}
        level = r.get("level") if isinstance(r, dict) else None
        if level not in REGION_ORDER:
            continue
        key = r["key"]
        levels[key] = level
        before = prev_levels.get(key)
        last = _iso(alerted.get(key))
        cooled = last is None or now - last >= timedelta(hours=REGION_JUMP_COOLDOWN_HOURS)
        if level not in ("HIGH", "CRITICAL"):
            pending.pop(key, None)
            continue
        waiting = pending.get(key)
        if waiting and waiting.get("from") in REGION_ORDER:
            pending.pop(key)
            if cooled:
                jumps.append({**r, "previous_level": waiting["from"], "confirmed_by": "two_runs"})
        elif (before in REGION_ORDER and REGION_ORDER.index(level) - REGION_ORDER.index(before) >= 2 and cooled):
            if _airspace_confirms(r):
                jumps.append({**r, "previous_level": before, "confirmed_by": "airspace"})
            else:
                pending[key] = {"from": before, "since": now.isoformat()}
    return jumps, levels, pending


def war_odds_crossings(regions, prev_notify, now):
    """
    開戰機率升到 WAR_ODDS_ALERT_MIN 以上：預測市場可能被一筆大單短暫推高，所以連續兩輪（約 4 小時）都在門檻以上才通知；
    回落就取消待確認。沒有 war_odds（無合格盤口或資料缺）的輪次不取消也不確認。同一地區 WAR_ODDS_COOLDOWN_HOURS 內不重複。
    回傳 (要通知的地區, pending)。
    """
    pending = dict((prev_notify or {}).get("war_odds_pending") or {})
    alerted = (prev_notify or {}).get("war_odds_alerted") or {}
    hits = []
    for r in regions or []:
        odds = r.get("war_odds") if isinstance(r, dict) else None
        prob = odds.get("prob") if isinstance(odds, dict) else None
        if not isinstance(r, dict) or not _valid_number(prob, 100):
            continue
        key = r.get("key")
        if prob < WAR_ODDS_ALERT_MIN:
            pending.pop(key, None)
            continue
        last = _iso(alerted.get(key))
        if last is not None and now - last < timedelta(hours=WAR_ODDS_COOLDOWN_HOURS):
            pending.pop(key, None)
            continue
        if key in pending:
            hits.append({**r, "war_odds_first": pending[key].get("prob")})
        else:
            pending[key] = {"since": now.isoformat(), "prob": prob}
    return hits, pending


def region_watch_hits(watch, prev_notify, now):
    """
    地區清單建議（region_watch.py）：名單外國家的戰爭題目變多（add:國家）、名單內地區長期低分且題目變少（retire:key）。
    連續兩輪都成立才提醒，同一項 REGION_WATCH_COOLDOWN_DAYS 天內不重複；預測市場本輪沒資料時不確認也不取消。
    名單外國家只提醒，不會自動新增或移除地區。回傳 (hits, pending)。
    """
    pending = dict((prev_notify or {}).get("region_watch_pending") or {})
    alerted = (prev_notify or {}).get("region_watch_alerted") or {}
    if not isinstance(watch, dict) or not watch.get("available"):
        return [], pending
    wars = hot_wars()
    current = {f"add:{c['country']}": c for c in watch.get("candidates") or []}
    # A region tagged as an active war or recent strike is never suggested for removal.
    current.update({f"retire:{r['key']}": r for r in watch.get("retire") or [] if r["key"] not in wars})
    hits, waiting = [], {}
    for item, row in current.items():
        last = _iso(alerted.get(item))
        if last is not None and now - last < timedelta(days=REGION_WATCH_COOLDOWN_DAYS):
            continue
        waiting[item] = pending.get(item) or now.isoformat()
        if item in pending:
            hits.append({**row, "item": item})
    return hits, waiting


def build_region_watch_alert(hits) -> str:
    lines = ["🗺 WARHUBS 地區清單建議"]
    for h in hits:
        if h["item"].startswith("add:"):
            lines.append(f"• 考慮新增「{h['country']}」：預測市場有 {h['markets']} 題戰爭相關題目，"
                         f"累計交易約 ${h['volume']:,}")
            if h.get("top"):
                lines.append(f"  交易最多：「{h['top']}」")
        else:
            lines.append(f"• 考慮移除「{h['name']}」：14 天內最高只有 {h['max_score']} 分，"
                         f"相關題目由最多 {h['markets_peak']} 題降到約 {h['markets_now']:g} 題")
    lines.append("只是提醒，網站不會自動增減地區，要不要改由你決定。")
    lines.append("此通知只送站長，不會發到公開頻道。")
    return "\n".join(lines)


def build_war_odds_alert(regions) -> str:
    lines = ["📈 *WARHUBS 開戰機率升高（連續兩輪）*", datetime.now(timezone.utc).strftime("%H:%M UTC"), ""]
    for r in regions:
        o = r["war_odds"]
        end = str(o.get("end_date") or "")[:10]
        lines.append(f"• {r.get('flag', '')} {r.get('name', r.get('key'))}：{round(o['prob'])}%")
        lines.append(f"  「{o.get('question_zh') or o.get('question')}」" + (f"（截止 {end}）" if end else ""))
    lines += ["", "這是預測市場的交易價格，不是本站判斷，也不改變地區分數。", f"🔗 {SITE}"]
    return "\n".join(lines).strip()


def build_region_jump_alert(jumps) -> str:
    names = {"WATCH": "觀察", "ELEVATED": "升高", "HIGH": "HIGH", "CRITICAL": "CRITICAL"}
    lines = ["🚨 WARHUBS 地區風險跳升"]
    for r in jumps:
        score = _fmt_score(r.get("score"))
        lines.append(f"• {r.get('flag', '')} {r.get('name', r['key'])}：{names[r['previous_level']]} → "
                     f"{names[r['level']]}（{score}）")
        if r.get("confirmed_by") == "airspace":
            lines.append("  禁航公告同步升高，立即通知")
        elif r.get("confirmed_by") == "two_runs":
            lines.append("  已連續兩輪維持 HIGH 以上")
        delta = (r.get("factors") or {}).get("gdelt_delta")
        if _valid_number(delta) and delta >= 100:
            lines.append(f"  新聞量約為平常的 {round(1 + delta / 100)} 倍")
        head = r.get("headline") or {}
        if head.get("title"):
            lines.append(f"  主要新聞：{head['title']}")
    lines.append(f"這是人工權重觀察，不是開戰機率；請交叉查證。{SITE}")
    lines.append("此通知只送站長，不會發到公開頻道。")
    return "\n".join(lines)


def _target_key(kind, target):
    # Public data must not disclose private chat IDs or webhook credentials.
    return hashlib.sha256(f"{kind}:{target}".encode()).hexdigest()


async def _send_all(messages, level="NORMAL", tg_chats=None, completed=None, pacer=None, discord=True):
    """Return acknowledged results per destination; skip previously acknowledged targets."""
    if not messages:
        return {}
    pacer = pacer or TelegramPacer()
    completed = completed or {}
    chats = list(dict.fromkeys(c for c in (
        tg_chats if tg_chats is not None else [TELEGRAM_CHAT_ID]) if c))
    targets = [(_target_key("telegram", c), "telegram", c)
               for c in chats if TELEGRAM_BOT_TOKEN]
    if DISCORD_WEBHOOK and discord:
        targets.append((_target_key("discord", DISCORD_WEBHOOK), "discord", DISCORD_WEBHOOK))
    results = {key: True for key, _, _ in targets if completed.get(key)}
    pending = [t for t in targets if not completed.get(t[0])]
    if not targets:
        print("ℹ️ 未設定推播 Secrets，跳過推播")
        return {}
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=15)) as session:
        for key, kind, target in pending:
            results[key] = True
            for msg in messages:
                try:
                    ok = (await send_telegram(session, msg, target, pacer=pacer) if kind == "telegram"
                          else await send_discord(session, msg, level))
                except Exception as exc:
                    # Exception strings may contain bot tokens or webhook URLs.
                    print(f"❌ {kind} 推播例外：{type(exc).__name__}")
                    ok = False
                results[key] = results[key] and ok
    return results


# ─── 主流程：定時回報 + 即時異常 ─────────────────────────────
async def run_pizza_notification(data: dict, prev_notify: dict | None = None) -> dict:
    """Pizza surge check for the hourly pizza-only update: the same owner-only rule as the full run
    (two hot shops or one EXTREME, confirmed on two consecutive readings, cooldown after delivery).
    Every other notification state is carried over unchanged."""
    prev_notify = prev_notify or {}
    new_notify = dict(prev_notify)
    now = datetime.now(timezone.utc)
    pacer = TelegramPacer(prev_notify.get("telegram_retry_at"))
    hot, pending = pizza_surge(data.get("pizza"), prev_notify, now)
    alerted = prev_notify.get("pizza_alerted")
    if ALERT_PIZZA and hot:
        level = (data.get("score") or {}).get("alert_level", "NORMAL")
        sent = await _send_all([build_pizza_alert(hot, data)], level, tg_chats=[TELEGRAM_CHAT_ID], pacer=pacer, discord=False)
        if sent and all(sent.values()):
            alerted, pending = now.isoformat(), None
    new_notify.update(pizza_pending=pending, pizza_alerted=alerted, telegram_retry_at=pacer.retry_at)
    return new_notify


async def run_notifications(data: dict, prev_notify: dict | None = None,
                            prev_level: str = "NORMAL", force_test: bool = False,
                            digest_only: bool = False):
    """
    回傳新的 _notify 狀態（供呼叫端寫回 data.json）。
    force_test=True 時略過事件條件，但仍遵守 Telegram 限流。
    """
    prev_notify = prev_notify or {}
    pacer = TelegramPacer(prev_notify.get("telegram_retry_at"))
    score = data.get("score", {})
    new_level = score.get("alert_level", "NORMAL")

    now = datetime.now(timezone.utc)
    bucket = int(now.timestamp() // 3600) // DIGEST_EVERY_HOURS

    firms = data.get("firms", {})
    hs_cnt = firms.get("conflict_total") if not firms.get("stale") and not firms.get("error") else None
    extreme_shops = [s for s in (data.get("pizza") or [])
                     if (s.get("spike_magnitude") or "").upper() == "EXTREME"]
    has_extreme = len(extreme_shops) > 0

    new_notify = {"bucket": prev_notify.get("bucket"), "level": new_level,
                  "pizza_extreme": has_extreme, "hotspots": hs_cnt, "hotspot_counter_version": 2}

    new_notify["digest_snapshot_at"] = prev_notify.get("digest_snapshot_at")
    # Retain a verified success independently of later checks or failed attempts.
    from notification_status import last_success
    new_notify["digest_success_at"] = last_success(prev_notify, now)

    if digest_only:
        # A saved-snapshot digest must not consume or replay event edges.
        for key in ("level", "pizza_extreme", "hotspots", "hotspot_counter_version",
                    "source_down_since", "source_alerted", "region_levels", "region_alerted", "region_pending",
                    "pizza_pending", "pizza_alerted", "war_odds_pending", "war_odds_alerted",
                    "region_watch_pending", "region_watch_alerted"):
            if key in prev_notify:
                new_notify[key] = prev_notify[key]
            else:
                new_notify.pop(key, None)

    # 收件對象：個人 chat 永遠收；公開頻道依 scope 決定
    personal = [TELEGRAM_CHAT_ID]
    both = [TELEGRAM_CHAT_ID, TELEGRAM_CHANNEL_ID]
    digest_targets = both if TELEGRAM_CHANNEL_SCOPE == "all" else personal

    # 測試：直接送一則到個人＋頻道，確認連線
    if force_test:
        result = await _send_all(["🔔 *WARHUBS 推播測試*\nTelegram／Discord 連線正常，"
                         "之後定時回報與異常警報都會送到這裡。\n\n" + build_digest(data)],
                        new_level, tg_chats=both, pacer=pacer)
        new_notify["telegram_retry_at"] = pacer.retry_at
        new_notify["delivery"] = {"test": result}
        return new_notify

    msgs, alert_msgs = [], []

    # 1) 定時回報：時段跳動才送（抗排程抖動、不重複）
    if prev_notify.get("bucket") != bucket or prev_notify.get("delivery_version") != 1:
        msgs.append(build_digest(data))

    # 2) 即時異常（邊緣觸發：條件「新成立」才推，避免洗版）
    if not digest_only and score.get("experimental") is False and ALERT_ESCALATION and new_level in LEVEL_ORDER and prev_level in LEVEL_ORDER \
            and LEVEL_ORDER.index(new_level) > LEVEL_ORDER.index(prev_level):
        alert_msgs.append(build_escalation(data, prev_level))


    prev_hs = prev_notify.get("hotspots", 0) or 0
    if not digest_only and ALERT_HOTSPOT and prev_notify.get("hotspot_counter_version") == 2 and hs_cnt is not None and hs_cnt >= HOTSPOT_SURGE_MIN and prev_hs > 0 \
            and hs_cnt >= prev_hs * HOTSPOT_SURGE_RATIO:
        alert_msgs.append(build_hotspot_alert(data, hs_cnt, prev_hs))

    # 3) 地區跳升：只送站長個人 chat；送達才記冷卻，沒送達下輪再試
    region_sent = {}
    if not digest_only:
        jumps, region_levels, region_pending = region_jumps(data.get("regions"), prev_notify, now)
        region_alerted = dict(prev_notify.get("region_alerted") or {})
        if ALERT_REGION_JUMP and jumps:
            region_sent = await _send_all([build_region_jump_alert(jumps)], new_level,
                                          tg_chats=personal, pacer=pacer, discord=False)
            if region_sent and all(region_sent.values()):
                region_alerted.update({r["key"]: now.isoformat() for r in jumps})
            else:
                # 沒送達：留成待確認，下一輪仍在 HIGH 以上就再送
                region_pending.update({r["key"]: {"from": r["previous_level"], "since": now.isoformat()} for r in jumps})
        new_notify["region_levels"] = region_levels
        new_notify["region_alerted"] = region_alerted
        new_notify["region_pending"] = region_pending

    # 3b) 披薩人流異常：只送站長個人 chat；連續兩輪才送，送達才記冷卻
    pizza_sent = {}
    if not digest_only:
        hot, pizza_pending = pizza_surge(data.get("pizza"), prev_notify, now)
        pizza_alerted = prev_notify.get("pizza_alerted")
        if ALERT_PIZZA and hot:
            pizza_sent = await _send_all([build_pizza_alert(hot, data)], new_level,
                                         tg_chats=personal, pacer=pacer, discord=False)
            if pizza_sent and all(pizza_sent.values()):
                pizza_alerted, pizza_pending = now.isoformat(), None
        new_notify["pizza_pending"] = pizza_pending
        new_notify["pizza_alerted"] = pizza_alerted

    # 3c) 開戰機率升到門檻以上：只送站長個人 chat；連續兩輪才送，送達才記冷卻
    if not digest_only:
        odds_hits, odds_pending = war_odds_crossings(data.get("regions"), prev_notify, now)
        odds_alerted = dict(prev_notify.get("war_odds_alerted") or {})
        if ALERT_WAR_ODDS and odds_hits:
            sent = await _send_all([build_war_odds_alert(odds_hits)], new_level,
                                   tg_chats=personal, pacer=pacer, discord=False)
            if sent and all(sent.values()):
                odds_alerted.update({r["key"]: now.isoformat() for r in odds_hits})
                for r in odds_hits:
                    odds_pending.pop(r["key"], None)
        new_notify["war_odds_pending"] = odds_pending
        new_notify["war_odds_alerted"] = odds_alerted

    # 3d) 地區清單建議：只送站長個人 chat；連續兩輪成立才送，送達才記冷卻
    if not digest_only:
        watch_hits, watch_pending = region_watch_hits(data.get("region_watch"), prev_notify, now)
        watch_alerted = dict(prev_notify.get("region_watch_alerted") or {})
        if ALERT_REGION_WATCH and watch_hits:
            sent = await _send_all([build_region_watch_alert(watch_hits)], new_level,
                                   tg_chats=personal, pacer=pacer, discord=False)
            if sent and all(sent.values()):
                for h in watch_hits:
                    watch_alerted[h["item"]] = now.isoformat()
                    watch_pending.pop(h["item"], None)
        new_notify["region_watch_pending"] = watch_pending
        new_notify["region_watch_alerted"] = watch_alerted

    # 4) 資料來源中斷／恢復：只送站長個人 chat，不送公開頻道與 Discord
    outage = {}
    if not digest_only:
        down_since, newly_down, recovered = source_outages(data.get("source_health"), prev_notify, now)
        alerted = {k: v for k, v in (prev_notify.get("source_alerted") or {}).items() if k in down_since}
        if ALERT_SOURCE_OUTAGE and (newly_down or recovered):
            outage = await _send_all([build_outage_alert(newly_down, recovered)], new_level,
                                     tg_chats=personal, pacer=pacer, discord=False)
            if outage and all(outage.values()):
                alerted.update({item["key"]: item["since"] for item in newly_down})
            else:
                # 沒送達：保留舊的已通知紀錄，恢復訊息下輪再試
                alerted.update({item["key"]: (prev_notify.get("source_alerted") or {})[item["key"]]
                                for item in recovered})
        new_notify["source_down_since"] = down_since
        new_notify["source_alerted"] = alerted

    # 異常警報：個人＋公開頻道都推；定時摘要：依頻道 scope
    alerts = await _send_all(alert_msgs, new_level, tg_chats=both, pacer=pacer)
    receipts = (prev_notify.get("digest_receipts", {})
                if prev_notify.get("digest_attempt_bucket") == bucket else {})
    digest = await _send_all(msgs, new_level, tg_chats=digest_targets, completed=receipts, pacer=pacer)
    if msgs:
        new_notify["digest_receipts"] = {k: True for k, ok in digest.items() if ok}
        new_notify["digest_attempt_bucket"] = bucket
        if digest and all(digest.values()):
            new_notify["bucket"] = bucket
            new_notify["digest_snapshot_at"] = data.get("updated_at")
            new_notify["digest_success_at"] = now.isoformat()
    else:
        new_notify["digest_receipts"] = receipts
        new_notify["digest_attempt_bucket"] = bucket
    new_notify["telegram_retry_at"] = pacer.retry_at
    new_notify["delivery_version"] = 1
    new_notify["delivery"] = {"checked_at": now.isoformat(), "alerts": alerts, "digest": digest,
                              **({"source_outage": outage} if outage else {}),
                              **({"region_jump": region_sent} if region_sent else {}),
                              **({"pizza_surge": pizza_sent} if pizza_sent else {})}
    return new_notify
