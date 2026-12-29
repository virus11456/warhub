"""
WarHub - 靜態網站資料抓取器
==========================
由 GitHub Actions 每 15 分鐘執行，輸出 data/data.json 供前端讀取。

資料來源：
- Pizza 指數: 自有 BestTime 帳號（Google 熱門時段；見 scripts/pizza_traffic.py）
  ─ Pentagon 周邊披薩店即時繁忙度、24h sparkline、DEFCON 等級
- Polymarket: gamma-api.polymarket.com 公開 API
  ─ 戰爭/衝突相關預測市場
- AVI 軍機追蹤: api.adsb.lol/v2/mil
  ─ 全球 ADS-B 軍用飛機即時位置（無金鑰、無速率限制）
- FIRMS 衛星火點: NASA MODIS 24h 全球 CSV
  ─ 真實衛星偵測到的火點（戰爭打擊、工業火災、森林火災均可見）
- EONET 自然事件: NASA Earth Observatory 即時自然事件清單
"""

import asyncio
import aiohttp
import json
import logging
import os
import re
from translations import cached_titles as translation_cache, update_cache, request_state, translate_groq, english_titles, taiwan_terms
from scoring import MODEL_VERSION, WEIGHTS, PEACE, number, risk_off_cluster, market_risk, market_average, aggregate, calculate_wpi
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from zoneinfo import ZoneInfo
except ImportError:  # Python < 3.9
    ZoneInfo = None

logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
log = logging.getLogger("warhub")

POLYMARKET_SEARCH = "https://gamma-api.polymarket.com/public-search"
POLYMARKET_API  = "https://gamma-api.polymarket.com/markets"
# Public ADS-B "/mil" feeds — try in order, both return identical schema
ADSB_MIL_FEEDS  = [
    "https://opendata.adsb.fi/api/v2/mil",
    "https://api.adsb.lol/v2/mil",
]
# NASA FIRMS — 24h global active fires (MODIS, no API key needed)
FIRMS_CSV_URL   = "https://firms.modaps.eosdis.nasa.gov/data/active_fire/modis-c6.1/csv/MODIS_C6_1_Global_24h.csv"
# NASA EONET — natural event feed (wildfires, volcanoes, etc.)
EONET_API       = "https://eonet.gsfc.nasa.gov/api/v3/events?status=open&days=7&limit=100"
# 披薩人流主要來源（使用者決定 2026-10-29）：公開熱門時段資料，自有 BestTime 只補缺；前台不顯示來源名稱
PIZZA_FEED_API = "https://www.pizzint.watch/api/dashboard-data"
# GDELT DOC 2.0 — 全球新聞衝突報導強度（免金鑰，限速每 5 秒 1 請求）
GDELT_API       = "https://api.gdeltproject.org/api/v2/doc/doc"
# USGS 地震 API — 核試驗場周邊淺層地震監測（免金鑰）
USGS_API        = "https://earthquake.usgs.gov/fdsnws/event/1/query"
# Wikimedia Pageviews — 戰爭相關條目瀏覽量（公眾焦慮指數，免金鑰）
WIKI_PV_API     = "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article/en.wikipedia/all-access/user"
# FAA NOTAM Search — 衝突區 FIR 領空限制/關閉（非官方端點，免金鑰）
NOTAM_API       = "https://notams.aim.faa.gov/notamSearch/search"
# BestTime.app Live Foot Traffic — Pentagon 周邊酒吧即時繁忙度（需 BESTTIME_API_KEY）
POLYMARKET_HISTORY_API = "https://clob.polymarket.com/prices-history"
BESTTIME_API    = "https://besttime.app/api/v1/forecasts/live"
# 歷史趨勢檔（供前端畫趨勢箭頭；保留 7 天）
HISTORY_FILE    = Path(__file__).resolve().parent.parent / "data" / "history.json"
DATA_DIR        = Path(__file__).resolve().parent.parent / "data"
DATA_FILE       = DATA_DIR / "data.json"
# 糧食進口月度歷史（近 5 年，供前端畫 1/3/5 年趨勢；逐步累積）
FOOD_HISTORY_FILE = DATA_DIR / "food_history.json"
# 共軍每日擾台架次歷史（過去 30 天，從國防部戰報新聞擷取；逐日累積）
PLA_HISTORY_FILE = DATA_DIR / "pla_adiz.json"
# 全指標每日快照長期封存（每日一筆、保留 ~2 年，供未來畫各指標長期趨勢）
METRICS_DAILY_FILE = DATA_DIR / "metrics_daily.json"
USER_AGENT      = "WarHub/1.0 (+https://github.com/virus11456/warhub)"

WAR_KEYWORDS = [
    "war", "strike", "airstrike", "attack", "invasion", "invade",
    "conflict", "ceasefire", "nuclear", "missile", "troops", "military",
    "annex", "blockade", "coup",
    "Iran", "Taiwan", "Ukraine", "Korea", "China",
    "Israel", "NATO",
]

# 用字界比對（允許複數型），避免 "war" 誤中 award / warming、"strike" 誤中 striker
_WAR_KW_RE = re.compile(
    r"\b(" + "|".join(re.escape(k.lower()) for k in WAR_KEYWORDS) + r")s?\b"
)

# 明顯與軍事衝突無關的主題（運動、娛樂、加密幣），先排除
# 例：'Will Iran win the 2026 FIFA World Cup?' 含 "Iran" 但不是戰爭市場
# 注意：不能排除 "GTA"——Polymarket 慣用「before GTA VI」當時間基準，
# 例如 'Russia-Ukraine Ceasefire before GTA VI?' 是正經的戰爭市場
from market_selection import EXCLUDE_KEYWORDS, excluded_market_title, selected_market_risk

# ─────────────────────────────────────────────────────────────
# 地區風險引擎設定
# 每個地區的風險分數 = Polymarket 盤口 + GDELT 新聞強度
#                     + FIRMS 衝突區火點 + 該區軍機活動 加權
# ─────────────────────────────────────────────────────────────
REGIONS = {
    "ukraine": {
        "name": "俄烏戰爭", "flag": "🇺🇦",
        "poly_kw": ["ukraine", "russia", "putin", "zelensky", "kyiv", "moscow", "crimea"],
        "gdelt_q": "(ukraine OR russia) (war OR strike OR attack OR offensive)",
        "firms": ["ukraine", "russia"],
        "avi_regions": ["歐洲"],
    },
    "mideast": {
        "name": "美伊 / 中東", "flag": "🇮🇷",
        # 2026-12-01: Yemen's Houthis and Saudi Arabia (a front of the Iran war since 2026-11) are part of this region.
        "poly_kw": ["iran", "israel", "hormuz", "khamenei", "hezbollah", "gaza",
                    "idf", "tehran", "strait", "houthi", "yemen", "saudi", "red sea"],
        "poly_search": ["houthi", "saudi"],
        "gdelt_q": "(iran OR israel OR houthi OR yemen OR saudi) (war OR strike OR attack OR nuclear)",
        "firms": ["iran", "israel", "lebanon", "syria", "iraq", "yemen", "gaza"],
        "avi_regions": ["中東", "歐亞 / 中東"],
    },
    "taiwan": {
        "name": "台海", "flag": "🇹🇼",
        "poly_kw": ["taiwan", "invade taiwan", "blockade taiwan", "xi jinping"],
        "poly_search": ["taiwan"],
        "gdelt_q": "(taiwan china) (invasion OR military OR blockade OR war)",
        "firms": ["taiwan"],
        "avi_regions": ["西太平洋"],
    },
    "korea": {
        "name": "朝鮮半島", "flag": "🇰🇵",
        "poly_kw": ["north korea", "kim jong", "dprk", "pyongyang"],
        "poly_search": ["north korea"],
        "gdelt_q": '"north korea" (missile OR nuclear OR war OR attack)',
        "firms": ["korea"],
        "avi_regions": ["西太平洋"],
    },
    "southsea": {
        "name": "南海爭議", "flag": "🌊",
        "poly_kw": ["south china sea", "philippines", "scarborough", "spratly"],
        "poly_search": ["south china sea", "philippines"],
        "gdelt_q": '"south china sea" (conflict OR military OR clash OR standoff)',
        "firms": [],
        "avi_regions": ["西太平洋"],
    },
    "cuba": {
        # Added 2026-12-29 after the US strike on Havana (2026-12-28).
        "name": "美古衝突", "flag": "🇨🇺",
        "poly_kw": ["cuba", "havana", "guantanamo"],
        "poly_search": ["cuba"],
        "gdelt_q": "(cuba OR havana) (war OR strike OR attack OR military OR blockade)",
        # No fire area: sugar-cane burning (December-April) would drown any conflict signal.
        "firms": [],
        "avi_regions": ["加勒比海"],
    },
}

# 和平方向的盤（停火/協議）— 機率高代表風險下降，計分時反向
PEACE_MARKERS = ["ceasefire", "peace", "truce", "deal", "agreement", "normalization"]

# 公眾焦慮指數：監控的維基百科條目（瀏覽量激增 = 大眾感知風險上升）
WIKI_ANXIETY_PAGES = [
    "World_War_III",
    "Nuclear_warfare",
    "Doomsday_Clock",
    "Fallout_shelter",
    "Emergency_Alert_System",
]

# 各地區監控的 FIR（飛航情報區）— NOTAM 領空限制/關閉監測
REGION_FIRS = {
    "ukraine":  ["UKBV"],           # 基輔
    "mideast":  ["OIIX", "LLLL"],   # 德黑蘭、特拉維夫
    "taiwan":   ["RCAA"],           # 台北
    "korea":    ["ZKKP"],           # 平壤
    "southsea": ["RPHI"],           # 馬尼拉
    "cuba":     ["MUFH"],           # 哈瓦那
}

# NOTAM 內容的警戒關鍵字
NOTAM_DANGER_RE = re.compile(
    r"\b(CLSD|CLOSED|PROHIBITED|DANGER|RESTRICTED|MILITARY EXER|MISSILE|GPS JAMMING|CONFLICT ZONE)\b",
    re.IGNORECASE,
)
NOTAM_CLOSURE_RE = re.compile(r"AIRSPACE\s+(IS\s+)?(CLSD|CLOSED)", re.IGNORECASE)

# Pentagon 周邊酒吧（反向指標：下班後異常冷清 = 幕僚留守加班）
# BestTime Live API 只在酒吧營業且 Google 有即時資料時回傳 busyness
PENTAGON_BARS = [
    {"name": "Crystal City Sports Pub", "address": "529 23rd St S, Arlington, VA"},  # replaces Siné (permanently closed 2026)
    {"name": "Freddie's Beach Bar",     "address": "555 23rd St S, Arlington, VA"},
    {"name": "Highline RxR",            "address": "2010 Crystal Dr, Arlington, VA"},
    {"name": "Ireland's Four Courts",   "address": "2051 Wilson Blvd, Arlington, VA"},
]
# 只在美東傍晚下班時段查詢（省 API credit、也是訊號最關鍵的時段）
BAR_QUERY_ET_HOURS = range(16, 24)  # 16:00–23:59 ET

# 核試驗場座標（USGS 地震監測用）
NUCLEAR_TEST_SITES = [
    {"key": "punggye",  "name": "豐溪里（北韓）",     "lat": 41.28,  "lon": 129.09},
    {"key": "novaya",   "name": "新地島（俄羅斯）",   "lat": 73.40,  "lon": 54.80},
    {"key": "lopnur",   "name": "羅布泊（中國）",     "lat": 41.50,  "lon": 88.30},
    {"key": "nevada",   "name": "內華達 NNSS（美國）", "lat": 37.12,  "lon": -116.05},
    {"key": "semnan",   "name": "塞姆南（伊朗疑似）", "lat": 35.20,  "lon": 53.90},
]


def _yes_token(market: dict):
    """CLOB token id of the YES outcome (needed for price history); None when the pairing is unclear."""
    try:
        tokens = json.loads(market.get("clobTokenIds") or "[]")
        outcomes = json.loads(market.get("outcomes") or "[]")
        i = [str(o).strip().lower() for o in outcomes].index("yes")
        return str(tokens[i]) if len(tokens) == len(outcomes) else None
    except (TypeError, ValueError, IndexError):
        return None


async def fetch_market_history(session: aiohttp.ClientSession, polymarket: list[dict]) -> None:
    """
    近 30 天每日 YES 價格（Polymarket CLOB prices-history，免費、免金鑰），只抓台海卡片會顯示的前 3 題。
    寫入 market["history_30d"] = [{at, p(0-100)}]；失敗時不寫，前端只顯示目前報價。
    """
    from taiwan_insights import taiwan_markets
    ids = {m["id"] for m in taiwan_markets(polymarket, datetime.now(timezone.utc))[:3]}
    async def one(market):
        try:
            async with session.get(POLYMARKET_HISTORY_API, params={"market": market["yes_token"], "interval": "1m", "fidelity": 1440},
                                   timeout=aiohttp.ClientTimeout(total=15), headers={"User-Agent": USER_AGENT}) as resp:
                if resp.status != 200:
                    log.warning(f"Polymarket history {market['slug']} HTTP {resp.status}")
                    return
                rows = (await resp.json()).get("history") or []
        except Exception as e:
            log.warning(f"Polymarket history {market.get('slug')} failed: {type(e).__name__}")
            return
        points = []
        for row in rows:
            t, p = row.get("t") if isinstance(row, dict) else None, row.get("p") if isinstance(row, dict) else None
            if isinstance(t, (int, float)) and isinstance(p, (int, float)) and not isinstance(p, bool) and 0 <= p <= 1:
                points.append({"at": datetime.fromtimestamp(t, timezone.utc).isoformat(), "p": round(p * 100, 2)})
        if len(points) >= 2:
            market["history_30d"] = points[-31:]
    await asyncio.gather(*(one(m) for m in polymarket if m.get("id") in ids and m.get("yes_token")))


# ─────────────────────────────────────────────────────────────
# Polymarket data
# ─────────────────────────────────────────────────────────────
def _parse_outcome_prices(market: dict) -> tuple[float | None, float | None]:
    """
    Polymarket Gamma API 回傳的 outcomes / outcomePrices 是 JSON 字串
    (e.g. '["Yes","No"]' 和 '["0.545","0.455"]')，需先解析。
    回傳 (yes_price, no_price)。
    """
    outcomes_raw = market.get("outcomes")
    prices_raw   = market.get("outcomePrices")
    try:
        names  = json.loads(outcomes_raw) if isinstance(outcomes_raw, str) else outcomes_raw
        prices = json.loads(prices_raw)   if isinstance(prices_raw, str)   else prices_raw
    except (json.JSONDecodeError, TypeError):
        return None, None

    if not names or not prices or len(names) != len(prices):
        return None, None

    yes = no = None
    for name, price in zip(names, prices):
        try:
            p = float(price)
            if not 0 <= p <= 1: continue
        except (TypeError, ValueError):
            continue
        n = (name or "").lower()
        if n == "yes":
            yes = p
        elif n == "no":
            no = p
    return yes, no


async def _search_region_markets(session: aiohttp.ClientSession, seen_ids: set) -> list[dict]:
    """
    Region keyword search (Polymarket public-search), one request per poly_search keyword.
    Low-volume regional markets (e.g. China x Taiwan) fall outside the top 300 geopolitics markets by
    24h volume, which left Taiwan and Korea scored as if no market existed. A failed search only loses
    that region's extra markets.
    """
    found = []
    for query in [q for cfg in REGIONS.values() for q in cfg.get("poly_search") or []]:
        try:
            async with session.get(
                POLYMARKET_SEARCH, params={"q": query, "limit_per_type": 20, "events_status": "active"},
                timeout=aiohttp.ClientTimeout(total=15), headers={"User-Agent": USER_AGENT},
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Polymarket search '{query}' returned {resp.status}")
                    continue
                data = await resp.json()
        except Exception as e:
            log.warning(f"Polymarket search '{query}' failed: {type(e).__name__}")
            continue
        for event in (data.get("events") if isinstance(data, dict) else None) or []:
            for m in (event.get("markets") if isinstance(event, dict) else None) or []:
                if not isinstance(m, dict) or m.get("closed") or m.get("active") is False:
                    continue
                mid = m.get("conditionId") or m.get("id")
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    found.append(m)
    return found


def _war_candidate(m: dict) -> dict | None:
    """A Gamma market → our market row, or None when it is not a scorable war/conflict question."""
    if excluded_market_title(m.get("question") or ""):
        return None
    yes_price, no_price = _parse_outcome_prices(m)
    if yes_price is None or no_price is None:
        return None
    candidate = {
        "id":         m.get("conditionId") or m.get("id"),
        "question":   m.get("question"),
        "yes_price":  yes_price,
        "no_price":   no_price,
        "volume":     float(m.get("volume", 0) or 0),
        "category":   m.get("category") or "geopolitics",
        "slug":       m.get("slug"),
        "end_date":   m.get("endDate"),
        "yes_token":  _yes_token(m),
    }
    risk = selected_market_risk(candidate)
    if risk is None:
        return None
    candidate["risk_score"] = round(risk, 2)
    return candidate


async def fetch_polymarket(session: aiohttp.ClientSession) -> list[dict]:
    """從 Polymarket Gamma API 抓取戰爭/衝突相關市場"""
    # gamma API 單頁上限 100 筆，抓 3 頁並按 24h 交易量排序，
    # 確保大交易量的戰爭市場（俄烏停火等）不會因分頁被漏掉
    markets = []
    seen_ids = set()
    try:
        # /markets accepts tag_id; tag_slug is not a documented market filter.
        async with session.get("https://gamma-api.polymarket.com/tags/slug/geopolitics",
                               timeout=aiohttp.ClientTimeout(total=15)) as resp:
            resp.raise_for_status()
            tag = await resp.json()
        if not tag.get("id"):
            raise ValueError("geopolitics tag unavailable")
        for offset in (0, 100, 200):
            params = {
                "limit": 100, "offset": offset,
                "active": "true", "closed": "false",
                "tag_id": str(tag["id"]),
                "order": "volume24hr", "ascending": "false",
            }
            async with session.get(
                POLYMARKET_API, params=params,
                timeout=aiohttp.ClientTimeout(total=15),
                headers={"User-Agent": USER_AGENT},
            ) as resp:
                if resp.status != 200:
                    log.warning(f"Polymarket returned {resp.status} (offset={offset})")
                    break
                data = await resp.json()

            page = data if isinstance(data, list) else data.get("data", [])
            if not page:
                break
            for m in page:
                mid = m.get("conditionId") or m.get("id")
                if mid not in seen_ids:
                    seen_ids.add(mid)
                    markets.append(m)
            if len(page) < 100:
                break
        log.info(f"Fetched {len(markets)} Polymarket markets")
    except Exception as e:
        log.error(f"Polymarket error: {e}")
    if not markets:
        return []  # main list failed: keep the previous-snapshot fallback instead of a region-only partial list
    extra = await _search_region_markets(session, seen_ids)
    log.info(f"Region search added {len(extra)} Polymarket markets")

    war_markets = [c for c in map(_war_candidate, markets + extra) if c is not None]
    log.info(f"Filtered {len(war_markets)} war-related markets")
    await _translate_market_questions(session, war_markets)
    return war_markets


# ─────────────────────────────────────────────────────────────
# AVI - Military aviation tracking via adsb.lol
# ─────────────────────────────────────────────────────────────
# ICAO type code → role mapping
_TANKERS = {"K35R", "K35E", "K35", "K135", "KC135", "KC46", "K46",
            "KC10", "KDC1", "VC10", "A332", "A330MRTT"}
_AWACS   = {"E3", "E3CF", "E3TF", "E767", "E7", "E737", "A50",
            "E2", "E2C", "E2D", "E8", "E8C", "E8B"}
_UAV     = {"GLOB", "RQ4", "GHWK", "MQ9", "Q9", "MQ4", "HALE",
            "HERN", "RPAS", "MQ1", "SHE2"}
_TRANSPORT = {"C5", "C5M", "C17", "C130", "C30J", "C160", "A400", "C295", "B350"}
_FIGHTER = {"F15", "F16", "F18", "F22", "F35", "FA18", "EUFI", "TYPH", "RFAL"}
_C4ISR   = {"RC35", "RC135", "E6", "E6B", "P3", "P8", "P8I", "U2"}

# ICAO type → human-readable label (subset)
_TYPE_NAMES = {
    "K35R": "KC-135R", "K35E": "KC-135E", "K135": "KC-135",
    "K46": "KC-46A",   "KC46": "KC-46A",  "KC10": "KC-10",
    "C5":  "C-5",      "C5M":  "C-5M Super Galaxy",
    "C17": "C-17 Globemaster III",
    "C130": "C-130",   "C30J": "C-130J",
    "A400": "A400M",
    "E3":  "E-3 Sentry", "E3CF": "E-3 Sentry", "E3TF": "E-3 Sentry",
    "E7":  "E-7A Wedgetail", "E737": "E-7A Wedgetail",
    "E767": "E-767", "E2": "E-2 Hawkeye", "E2C": "E-2C", "E2D": "E-2D",
    "E8C": "E-8C JSTARS", "E8B": "E-8B",
    "GLOB": "RQ-4 Global Hawk", "RQ4": "RQ-4 Global Hawk",
    "MQ9": "MQ-9 Reaper",  "Q9": "MQ-9 Reaper",
    "MQ4": "MQ-4 Triton",  "MQ1": "MQ-1 Predator",
    "F22": "F-22 Raptor",  "F35": "F-35 Lightning II",
    "F15": "F-15", "F16": "F-16", "F18": "F/A-18", "FA18": "F/A-18",
    "P8":  "P-8 Poseidon", "P8I": "P-8I Neptune",
    "RC135": "RC-135 Rivet Joint", "RC35": "RC-135",
    "E6":  "E-6B Mercury", "E6B": "E-6B Mercury",
    "U2":  "U-2 Dragon Lady",
}


def _classify_aircraft(t: str) -> str:
    """Map ICAO type code to a role category"""
    t = (t or "").upper()
    if t in _TANKERS:   return "tanker"
    if t in _AWACS:     return "awacs"
    if t in _UAV:       return "uav"
    if t in _TRANSPORT: return "transport"
    if t in _FIGHTER:   return "fighter"
    if t in _C4ISR:     return "c4isr"
    return "other"


def _region_from_latlon(lat, lon) -> str:
    """Rough geographic region for display"""
    if lat is None or lon is None:
        return "未知"
    if 24 <= lat <= 50 and -125 <= lon <= -66:
        return "北美"
    if 15 <= lat < 24 and -90 <= lon <= -60:
        return "加勒比海"
    if 35 <= lat <= 72 and -10 <= lon <= 60:
        return "歐洲"
    if 30 <= lat <= 60 and 60 <= lon <= 140:
        return "歐亞 / 中東"
    if 12 <= lat <= 35 and 25 <= lon <= 60:
        return "中東"
    if 5 <= lat <= 50 and 100 <= lon <= 145:
        return "西太平洋"
    if -45 <= lat <= 5 and 90 <= lon <= 180:
        return "南太平洋"
    return f"{lat:.1f},{lon:.1f}"


async def fetch_aviation(session: aiohttp.ClientSession) -> dict:
    """
    從公開 ADS-B 鏡像抓取目前全球可見的軍用飛機。
    依序試 ADSB_MIL_FEEDS，遇到第一個成功就用。
    回傳 {summary: {tankers, awacs, uav, ...}, aircraft: [...], source}
    """
    payload = None
    used_source = None
    for url in ADSB_MIL_FEEDS:
        try:
            async with session.get(
                url,
                timeout=aiohttp.ClientTimeout(total=20),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            ) as resp:
                if resp.status != 200:
                    log.warning(f"AVI feed {url} returned {resp.status}, trying next")
                    continue
                payload = await resp.json()
                used_source = url
                break
        except Exception as e:
            log.warning(f"AVI feed {url} failed: {e}, trying next")
            continue

    if payload is None:
        log.error("All AVI feeds unavailable")
        return {"summary": {"tankers": 0, "awacs": 0, "uav": 0,
                            "transport": 0, "fighter": 0, "c4isr": 0,
                            "total": 0, "anomaly_pct": 0},
                "aircraft": [],
                "source": None,
                "error": "all_feeds_unavailable"}

    raw = payload.get("ac", []) or []
    counts = {"tanker": 0, "awacs": 0, "uav": 0,
              "transport": 0, "fighter": 0, "c4isr": 0, "other": 0}
    aircraft = []

    for a in raw:
        t       = (a.get("t") or "").upper()
        flight  = (a.get("flight") or "").strip()
        hexid   = (a.get("hex") or "").upper()
        alt     = a.get("alt_baro")
        lat, lon = a.get("lat"), a.get("lon")
        role    = _classify_aircraft(t)
        counts[role] = counts.get(role, 0) + 1

        # 只把「值得追蹤的類型」放進 aircraft list
        if role not in ("other",):
            try:
                alt_ft = int(alt) if alt and alt != "ground" else 0
            except (ValueError, TypeError):
                alt_ft = 0
            aircraft.append({
                "icao24":   hexid,
                "callsign": flight or "—",
                "type":     _TYPE_NAMES.get(t, t or "—"),
                "type_code": t,
                "role":     role,
                "alt_ft":   alt_ft,
                "lat":      lat,
                "lon":      lon,
                "region":   _region_from_latlon(lat, lon),
            })

    # 排序：先 tanker、awacs、uav，然後依 callsign
    role_order = {"awacs": 0, "uav": 1, "tanker": 2, "c4isr": 3,
                  "fighter": 4, "transport": 5, "other": 9}
    aircraft.sort(key=lambda a: (role_order.get(a["role"], 99), a["callsign"]))

    summary = {
        "tankers":   counts["tanker"],
        "awacs":     counts["awacs"],
        "uav":       counts["uav"],
        "transport": counts["transport"],
        "fighter":   counts["fighter"],
        "c4isr":     counts["c4isr"],
        "total":     len(raw),
    }
    log.info(f"AVI: {summary['total']} mil aircraft global ({used_source}); "
             f"tankers={summary['tankers']} awacs={summary['awacs']} "
             f"uav={summary['uav']} transport={summary['transport']}")

    region_counts = {}
    for a in aircraft:
        if a["alt_ft"] > 0:
            region_counts[a["region"]] = region_counts.get(a["region"], 0) + 1
    return {"summary": summary, "aircraft": aircraft[:30], "region_counts": region_counts, "source": used_source}


# ─────────────────────────────────────────────────────────────
# FIRMS - NASA satellite fire detections (24h global, no key)
# ─────────────────────────────────────────────────────────────
# Typical 24h global MODIS fire pixel count. Used as the divisor for
# the "vs baseline" delta. We can refine this once we accumulate history.
FIRMS_TYPICAL_24H = 6500


def _firms_region(lat: float, lon: float) -> str:
    if 24 <= lat <= 50 and -125 <= lon <= -66:  return "north_america"
    if 35 <= lat <= 72 and -10 <= lon <= 60:    return "europe_russia"
    if 30 <= lat <= 45 and 30 <= lon <= 60:     return "middle_east"
    if 5 <= lat <= 50 and 60 <= lon <= 145:     return "asia"
    if -10 <= lat <= 35 and -20 <= lon <= 55:   return "africa"
    if -55 <= lat <= 12 and -82 <= lon <= -34:  return "south_america"
    if -45 <= lat <= 5 and 110 <= lon <= 180:   return "oceania"
    return "other"


# Conflict regions of interest, for hotspot tagging
_CONFLICT_BBOX = {
    "ukraine":  (44, 53, 22, 41),    # lat_min, lat_max, lon_min, lon_max
    # 只框「與烏克蘭戰爭相關的俄羅斯西部」（含烏軍無人機常打的伏爾加加勒/薩馬拉/
    # 韃靼斯坦煉油廠），排除西伯利亞——否則夏季西伯利亞野火(FRP 上千 MW)會被誤標為衝突火點
    "russia":   (46, 56, 30, 52),
    "israel":   (29, 34, 33, 36),
    "lebanon":  (33, 35, 35, 37),
    "syria":    (32, 38, 35, 42),
    "iran":     (25, 40, 44, 64),
    "iraq":     (29, 38, 38, 49),
    "yemen":    (12, 19, 42, 54),
    "gaza":     (31.2, 31.7, 34, 35),
    "taiwan":   (21, 26, 119, 123),
    "korea":    (33, 43, 124, 131),
}


def _firms_conflict_label(lat: float, lon: float) -> str | None:
    for name, (lat0, lat1, lon0, lon1) in _CONFLICT_BBOX.items():
        if lat0 <= lat <= lat1 and lon0 <= lon <= lon1:
            return name
    return None


async def fetch_firms(session: aiohttp.ClientSession) -> dict:
    """
    從 NASA 公開 CSV 下載 24h MODIS 火點，回傳統計 + 衝突區熱點。
    """
    try:
        async with session.get(
            FIRMS_CSV_URL,
            timeout=aiohttp.ClientTimeout(total=30),
            headers={"User-Agent": USER_AGENT},
        ) as resp:
            resp.raise_for_status()
            text = await resp.text()
    except Exception as e:
        log.error(f"FIRMS CSV fetch failed: {e}")
        return {"total_24h": 0, "delta_pct": "0%", "by_region": {},
                "conflict_hotspots": [], "high_conf_count": 0,
                "source": FIRMS_CSV_URL, "error": str(e)}

    import csv, io
    reader = csv.DictReader(io.StringIO(text))
    if not {"latitude", "longitude", "acq_date", "acq_time"}.issubset(reader.fieldnames or []):
        return {"error": "invalid_csv_schema", "total_24h": None}
    rows = list(reader)
    total = len(rows)

    by_region: dict[str, int] = {}
    conflict_hits: dict[str, list[dict]] = {}
    high_conf = 0

    for r in rows:
        try:
            lat = float(r["latitude"])
            lon = float(r["longitude"])
            frp = float(r.get("frp") or 0)
            conf = int(r.get("confidence") or 0)
        except (ValueError, TypeError, KeyError):
            continue

        if conf >= 80:
            high_conf += 1

        reg = _firms_region(lat, lon)
        by_region[reg] = by_region.get(reg, 0) + 1

        cl = _firms_conflict_label(lat, lon)
        if cl is not None:
            conflict_hits.setdefault(cl, []).append({
                "lat": round(lat, 3), "lon": round(lon, 3),
                "frp": round(frp, 1), "conf": conf,
                "daynight": r.get("daynight", ""),
                "acq_date": r.get("acq_date", ""),
                "acq_time": r.get("acq_time", ""),
            })

    # Top hotspots: per conflict region, keep top-3 by FRP
    top_hotspots = []
    for region_name, hits in conflict_hits.items():
        hits.sort(key=lambda h: h["frp"], reverse=True)
        for h in hits[:3]:
            top_hotspots.append({**h, "region": region_name})
    top_hotspots.sort(key=lambda h: h["frp"], reverse=True)

    delta_ratio = (total - FIRMS_TYPICAL_24H) / FIRMS_TYPICAL_24H if FIRMS_TYPICAL_24H else 0
    delta_pct   = f"{'+' if delta_ratio >= 0 else ''}{int(delta_ratio*100)}%"

    log.info(f"FIRMS: {total} fire pixels (24h), high-conf={high_conf}, "
             f"vs baseline {delta_pct}, conflict hotspots={len(top_hotspots)}")

    return {
        "total_24h":         total,
        "high_conf_count":   high_conf,
        "delta_pct":         delta_pct,
        "delta_ratio":       round(delta_ratio, 4),
        "by_region":         by_region,
        "conflict_hotspots": top_hotspots[:15],
        "conflict_counts": {k: len(v) for k, v in conflict_hits.items()},
        "conflict_total": sum(len(v) for v in conflict_hits.values()),
        "baseline_kind": "fixed_reference_not_7day_mean",
        "observed_at": max((r.get("acq_date", "") + "T" + r.get("acq_time", "0000")[:2] + ":" + r.get("acq_time", "0000")[2:] + ":00Z" for r in rows), default=None),
        "baseline_24h":      FIRMS_TYPICAL_24H,
        "source":            FIRMS_CSV_URL,
    }


async def fetch_eonet(session: aiohttp.ClientSession) -> list[dict]:
    """
    NASA EONET — 經人工策畫的全球自然事件（火災、火山、風暴等）。
    用作網站「即時事件 feed」。
    """
    try:
        async with session.get(
            EONET_API,
            timeout=aiohttp.ClientTimeout(total=15),
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
        ) as resp:
            resp.raise_for_status()
            # EONET sometimes negotiates to RSS — force JSON parse
            text = await resp.text()
            data = json.loads(text)
    except Exception as e:
        log.warning(f"EONET fetch failed: {e}")
        return []

    out = []
    for ev in data.get("events", []) or []:
        cat = (ev.get("categories") or [{}])[0]
        geom = max((ev.get("geometry") or ev.get("geometries") or [{}]), key=lambda g: g.get("date", ""))
        coords = geom.get("coordinates") or [None, None]
        out.append({
            "id":       ev.get("id"),
            "title":    ev.get("title"),
            "category": cat.get("title"),
            "date":     geom.get("date"),
            "lat":      coords[1] if len(coords) >= 2 else None,
            "lon":      coords[0] if len(coords) >= 2 else None,
            "link":     ev.get("link"),
        })
    log.info(f"EONET: {len(out)} active events")
    return out


# ─────────────────────────────────────────────────────────────
# GDELT — 全球新聞衝突報導強度（早期預警的領先指標）
# ─────────────────────────────────────────────────────────────
GDELT_BUDGET_SECONDS = 45
NOTAM_BUDGET_SECONDS = 30

def source_region_order(mapping, slot=None):
    """Rotate the first query by two-hour UTC slot to avoid budget starvation."""
    items = list(mapping.items())
    if not items: return items
    if slot is None: slot = int(datetime.now(timezone.utc).timestamp() // 7200)
    offset = slot % len(items)
    return items[offset:] + items[:offset]

class SourceBackoff(Exception):
    """Stop this collection cycle on access denial or upstream rate limiting."""

async def fetch_gdelt(session: aiohttp.ClientSession) -> dict:
    """
    對每個地區查詢 GDELT 48h 新聞量強度（佔全球報導百分比）。
    API 限速每 5 秒 1 請求（共享 IP 上更嚴）→ 逐區串行 + 重試遞增退避；
    仍失敗的地區沿用上一輪 data.json 的數值（標記 stale），確保
    保留歷史可追溯性；舊值不納入地區評分。
    回傳 {region_key: {latest, avg48h, delta_pct[, stale]}}
    """
    # 上一輪的數值作為 fallback
    prev = {}
    try:
        prev = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("gdelt") or {}
    except Exception:
        pass

    from gdelt_quality import timeline_metrics, cooldown_active, cooldown_deadline
    if cooldown_active(prev):
        return {k: {**v, 'stale': True} for k,v in prev.items() if k in REGIONS}
    cooldown = None
    out = {}
    async def collect():
        nonlocal cooldown
        first = True
        for key, cfg in source_region_order(REGIONS):
            if not first:
                await asyncio.sleep(5)
            first = False
            params = {
                "query": cfg["gdelt_q"],
                "mode": "timelinevol", "timespan": "48h", "format": "json",
            }
            # GDELT 對 GitHub 共享 runner IP 幾乎必被限速（回非 JSON → 失敗、沿用舊值）。
            # 因此「快速失敗」：少重試、短退避、短逾時，避免每次 run 白耗數分鐘（省 Actions 額度）。
            for attempt, backoff in ((1, 3), (2, 0)):
                try:
                    async with session.get(
                        GDELT_API, params=params,
                        timeout=aiohttp.ClientTimeout(total=12),
                        headers={"User-Agent": USER_AGENT},
                    ) as resp:
                        if resp.status in (401, 403, 429):
                            cooldown = cooldown_deadline(getattr(resp, 'headers', {}))
                            raise SourceBackoff(f"HTTP {resp.status}")
                        resp.raise_for_status()
                        text = await resp.text()
                    data = json.loads(text)  # 限速時會回純文字錯誤訊息 → 進 except
                    out[key] = timeline_metrics(data)
                    break
                except SourceBackoff:
                    raise
                except Exception as e:
                    if backoff:
                        await asyncio.sleep(backoff)
                    else:
                        log.warning(f"GDELT {key} failed after retries: {e}")

            if key not in out and key in prev:
                out[key] = {**prev[key], "stale": True}

    try:
        await asyncio.wait_for(collect(), timeout=GDELT_BUDGET_SECONDS)
    except (TimeoutError, SourceBackoff) as exc:
        log.warning("fetch_gdelt: stopped within source budget (%s); missing regions remain stale", type(exc).__name__)
    for key in REGIONS:
        if key not in out and key in prev:
            out[key] = {**prev[key], "stale": True}

    if cooldown:
        for key in REGIONS:
            out.setdefault(key, {'stale': True})['cooldown_until'] = cooldown
    fresh = sum(1 for v in out.values() if not v.get("stale"))
    log.info(f"GDELT: {fresh}/{len(REGIONS)} fresh, {len(out) - fresh} carried over")
    return out



GDELT_EVENTS_BUDGET_SECONDS = 40


async def fetch_gdelt_events(session: aiohttp.ClientSession, previous: dict | None = None) -> dict:
    """
    GDELT 2.0 Events 匯出檔（每 15 分鐘一批）的地區衝突事件報導佔比；DOC API 被共用 IP 限流時的備援。
    每輪 1 個清單 + 8 個批次檔（約 2 小時、<1 MB）；最新批次尚未上線時最多往前多試 4 批，不重試；失敗保留舊序列並標 stale，不補零。
    與 DOC timelinevol 是不同量測，另存於 gdelt_events，只和自己的 48 小時基準比較。
    """
    from datetime import timedelta
    from probe_gdelt_events import BASE, LIMIT, manifest_entries, rows_from_zip, rows_from_archive
    from gdelt_event_intensity import BATCHES, BATCH_EXTRA, batch_stamps, count_articles, sample, update_series, regional_metrics
    previous = previous or {}
    now = datetime.now(timezone.utc)
    state = {"provider": "gdelt_events", "attempted_at": now.isoformat(),
             "last_success_at": previous.get("last_success_at"), "latest_batch": previous.get("latest_batch")}
    new_sample = None

    async def get(url):
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15),
                               headers={"User-Agent": USER_AGENT}) as resp:
            if resp.status in (401, 403, 429):
                raise SourceBackoff(f"HTTP {resp.status}")
            resp.raise_for_status()
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                body.extend(chunk)
                if len(body) > LIMIT:
                    raise ValueError("download_limit")
        return bytes(body)

    async def collect():
        nonlocal new_sample
        entries = manifest_entries((await get(BASE + "lastupdate.txt")).decode())
        latest = entries["export"]
        # lastupdate.txt 常先於檔案上線：最新 1–3 批可能暫時 404。由新到舊逐批取，缺的往前補，
        # 最多多試 BATCH_EXTRA 批；視窗以實際取到的最舊／最新批次為準。
        stamps = batch_stamps(latest["batch"], BATCHES + BATCH_EXTRA)[::-1]
        got = []
        for stamp in stamps:
            if len(got) >= BATCHES:
                break
            try:
                blob = await get(BASE + f"{stamp}.export.CSV.zip")
                rows = (rows_from_zip(blob, latest, 61) if stamp == latest["batch"]
                        else rows_from_archive(blob, f"{stamp}.export.CSV", 61))
                got.append((stamp, rows))
            except SourceBackoff:
                raise
            except Exception as exc:
                log.warning("GDELT events batch %s skipped: %s", stamp, type(exc).__name__)
        if len(got) < BATCHES - 2:
            raise ValueError("insufficient_batches")
        got.sort()
        end = datetime.strptime(got[-1][0], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc)
        start = datetime.strptime(got[0][0], "%Y%m%d%H%M%S").replace(tzinfo=timezone.utc) - timedelta(minutes=15)
        new_sample = {**sample(count_articles([rows for _, rows in got]), start, end), "batches": len(got)}
        state.update(latest_batch=got[-1][0])

    try:
        await asyncio.wait_for(collect(), timeout=GDELT_EVENTS_BUDGET_SECONDS)
        state.update(status="available", last_success_at=now.isoformat())
    except Exception as exc:
        state.update(status="failed", error=type(exc).__name__)
        log.warning("GDELT events unavailable (%s); previous observations kept as stale", type(exc).__name__)
    state["series"] = update_series(previous.get("series"), new_sample, now)
    state["regions"] = regional_metrics(state["series"], now, fresh=new_sample is not None)
    scored = sum(1 for r in state["regions"].values() if r.get("score") is not None and not r.get("stale"))
    log.info("GDELT events: %s, %d samples, %d/%d regions scored", state["status"], len(state["series"]), scored, len(state["regions"]))
    return state

# ─────────────────────────────────────────────────────────────
# Google News RSS — 即時戰情快訊（早期預警：白宮/中國/戰爭升級相關頭條）
# 免金鑰、持續更新、不受 GDELT 對 GitHub runner IP 的限速影響
# ─────────────────────────────────────────────────────────────
# 需同時命中「升級動作」與「地緣主角」，過濾成與開戰預測相關的頭條
NEWS_QUERY = (
    "(war OR invasion OR airstrike OR missile OR mobilization OR ultimatum OR "
    "escalation OR nuclear OR ceasefire OR sanctions OR offensive OR troops OR strike) "
    '(Ukraine OR Russia OR China OR Taiwan OR Iran OR Israel OR "North Korea" OR '
    '"White House" OR Pentagon)'
)
GNEWS_RSS = "https://news.google.com/rss/search"
# 主題標記關鍵字（依序比對，先命中者為準）
NEWS_TOPICS = [
    ("古巴",  ["cuba", "havana", "guantanamo"]),
    ("俄烏",  ["ukrain", "russia", "russian", "kyiv", "kiev", "moscow", "putin", "zelensk", "crimea"]),
    ("中東",  ["iran", "israel", "gaza", "hezbollah", "hamas", "tehran", "netanyahu", "idf", "lebanon", "houthi",
              "yemen", "saudi", "riyadh"]),
    ("台海",  ["taiwan", "taipei", "taiwan strait", "cross-strait"]),
    ("朝鮮",  ["north korea", "pyongyang", "kim jong"]),
    ("南海",  ["south china sea", "scarborough", "philippine"]),
    ("白宮",  ["white house", "pentagon", "trump", "state department", "congress", "biden"]),
    ("中國",  ["china", "beijing", "xi jinping", "pla "]),
]

def _news_topic(title: str) -> str:
    t = (title or "").lower()
    for label, kws in NEWS_TOPICS:
        if any(k in t for k in kws):
            return label
    return "全球"

def _news_iso(pubdate: str) -> str:
    # RFC822 pubDate: "Mon, 13 Jul 2026 08:02:00 GMT" → ISO8601 (UTC)
    try:
        from email.utils import parsedate_to_datetime
        dt = parsedate_to_datetime(pubdate)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat()
    except Exception:
        return ""

def _taiwan_usage(items):
    """Taiwan names/terms in machine-made titles (new or cached); Chinese originals stay as written."""
    for item in items:
        if item.get("title_zh") and item.get("translation_status") in ("translated", "cached"):
            fixed = taiwan_terms(item["title_zh"])
            item.update(title=fixed, title_zh=fixed)


async def _translate_titles(session, items, tl="zh-TW", cached_titles=None):
    """Persist Chinese titles; short requests avoid oversized batch URLs.
    Reuse translations for unchanged originals and bound the entire translation stage.
    """
    cached = dict(cached_titles or {})
    if cached_titles is None:
        try:
            cached = translation_cache(json.loads(DATA_FILE.read_text(encoding="utf-8")), "news")
        except (OSError, ValueError, TypeError):
            pass
    cached = {original: translated for original, translated in cached.items()
              if isinstance(translated, str) and re.search(r"[\u3400-\u9fff]", translated)}
    if os.environ.get('WARHUB_TRANSLATION_PROVIDER') == 'groq' or os.environ.get('GROQ_API_KEY'):
        await translate_groq(session, items, cached)
        _taiwan_usage(items)
        return
    state = request_state(session)
    async def translate(item):
        original = item.get("title_en") or item.get("title", "")
        item["title_en"] = original
        item.pop("title_zh", None)
        item.pop("translation_error", None)
        item["title"] = original
        if re.search(r"[\u3400-\u9fff]", original):
            item.update(title_zh=original, translation_status="original")
            return
        if original in cached:
            item.update(title=cached[original], title_zh=cached[original], translation_status="cached")
            return
        item["translation_status"] = "unavailable"
        async with state['gate']:
            if state['failure']:
                item['translation_error'] = state['failure']
                return
            try:
                async with session.get("https://translate.googleapis.com/translate_a/single",
                    params={"client":"gtx", "sl":"auto", "tl":tl, "dt":"t", "q":original},
                    timeout=aiohttp.ClientTimeout(total=8)) as resp:
                    if resp.status != 200:
                        item['translation_error'] = f'http_{resp.status}'
                        if resp.status in (401, 403, 429) or resp.status >= 500:
                            state['failure'] = item['translation_error']
                        log.warning("title translation unavailable: HTTP %s", resp.status)
                        return
                    data = await resp.json(content_type=None)
                translated = "".join(seg[0] for seg in data[0] if seg and seg[0]).strip()
                if translated and re.search(r"[\u3400-\u9fff]", translated):
                    item.update(title=translated, title_zh=translated, translation_status="translated")
                else:
                    item['translation_error'] = 'invalid_translation'
            except Exception as exc:
                item['translation_error'] = type(exc).__name__
                log.warning("title translation unavailable: %s", type(exc).__name__)
    try:
        await asyncio.wait_for(asyncio.gather(*(translate(item) for item in items)), timeout=30)
    except asyncio.TimeoutError:
        for item in items:
            if not item.get('title_zh'):
                item.setdefault('translation_error', 'budget_exhausted')
        log.warning("title translation budget reached; completed translations retained")
    _taiwan_usage(items)
    log.info("Chinese news titles: %s/%s", sum(bool(i.get("title_zh")) for i in items), len(items))


async def _translate_market_questions(session, markets, cached=None):
    provided_cache = cached is not None
    cached = cached or {}
    try:
        if not provided_cache:
            cached = translation_cache(json.loads(DATA_FILE.read_text(encoding="utf-8")), "polymarket")
    except (OSError, ValueError, TypeError):
        pass
    titles = [{"title":m.get("question", "")} for m in markets]
    await _translate_titles(session, titles, cached_titles=cached)
    for market, title in zip(markets, titles):
        market.pop("question_zh", None)
        market.pop("translation_error", None)
        market['translation_status'] = title.get('translation_status', 'unavailable')
        if title.get('translation_error'):
            market['translation_error'] = title['translation_error']
        if title.get("title_zh"):
            translated = title["title_zh"]
            # Preserve deadline semantics: a "by" date must not become an event on that date.
            if re.search(r"\bby\s+", market.get("question", ""), re.I):
                translated = re.sub(r"(\d+\s*月\s*\d+\s*日)(?!前|之前)", r"\1前", translated)
            market["question_zh"] = re.sub(r"\s+x\s+", "與", translated)


async def fetch_gnews(session: aiohttp.ClientSession) -> dict:
    """One bounded RSS query per region (news_sampling.QUERIES); archive samples, translate only the display."""
    from news_sampling import QUERIES, parse_rss, merge_samples, headlines
    now = datetime.now(timezone.utc)
    try:
        previous_snapshot = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        previous = previous_snapshot.get("news_sampling") or {}
    except (OSError, ValueError):
        previous_snapshot, previous = {}, {}
    sample_file = DATA_DIR / "news_samples.json"
    if sample_file.exists():
        previous = json.loads(sample_file.read_text(encoding="utf-8"))
        if not isinstance(previous, dict) or not isinstance(previous.get("by_region"), dict):
            raise ValueError("Invalid saved news samples; stop rather than erase history")
    batches = {}
    blocked = False
    for key, query in QUERIES.items():
        batches[key] = {"status": "unavailable", "items": []}
        if blocked:
            continue
        try:
            async with session.get(GNEWS_RSS, params={"q": query, "hl": "en-US", "gl": "US", "ceid": "US:en"},
                                   timeout=aiohttp.ClientTimeout(total=15),
                                   headers={"User-Agent": USER_AGENT}) as response:
                if response.status in (401, 403, 429):
                    blocked = True
                response.raise_for_status()
                raw = bytearray()
                async for chunk in response.content.iter_chunked(65536):
                    raw.extend(chunk)
                    if len(raw) > 2 * 1024 * 1024:
                        raise ValueError("RSS response too large")
            batches[key] = {"status": "available", "items": parse_rss(raw, key, now)}
        except Exception as exc:
            log.warning("Regional RSS %s unavailable: %s", key, type(exc).__name__)
        await asyncio.sleep(0.6)
    sampling = merge_samples(previous, batches, now)
    sample_file = DATA_DIR / "news_samples.json"
    sample_file.parent.mkdir(parents=True, exist_ok=True)
    pending = sample_file.with_suffix(".tmp")
    pending.write_text(json.dumps(sampling, ensure_ascii=False), encoding="utf-8")
    pending.replace(sample_file)
    display = headlines(sampling, now)
    if not display and any(b["status"] != "available" for b in batches.values()):
        display = [{**row, "stale": True} for row in previous_snapshot.get("news", [])]
    await _translate_titles(session, display)
    public_summary = {**sampling, "by_region": {key: {k: v for k, v in row.items() if k != "records"}
                      for key, row in sampling["by_region"].items()}}
    return {"headlines": display, "sampling": public_summary}


# ─────────────────────────────────────────────────────────────
# 🇹🇼 台海軍事動態新聞（共軍擾台/軍演/軍艦穿越/國防部戰報）
#   直接用中文查詢 + hl=zh-TW，標題已是繁中免翻譯；為「新聞訊號」非精確計數。
# ─────────────────────────────────────────────────────────────
TW_MIL_QUERY = ("共軍 OR 解放軍 OR 擾台 OR 繞台 OR 台海 OR 台灣海峽 OR 防空識別區 "
                "OR 共機 OR 共艦 OR 東部戰區 OR 穿越台灣海峽")
# 只保留「台海／共軍動態」相關；濾掉混進來的他戰區與國內雜訊
TW_KEEP = ("台海", "臺海", "台灣海峽", "臺灣海峽", "穿越台灣海峽", "共軍", "解放軍",
           "中共軍", "共機", "共艦", "擾台", "繞台", "中線", "防空識別", "ADIZ",
           "東部戰區", "圍台", "國機國艦")
TW_DROP = ("伊朗", "以色列", "加薩", "加沙", "烏克蘭", "俄羅斯", "俄烏", "葉門",
           "胡塞", "黎巴嫩", "敘利亞", "哈瑪斯", "毒油", "福利站", "站哨", "外包", "諜戰劇", "電視劇", "影集", "電影")

def _tw_relevant(title: str) -> bool:
    t = title or ""
    if any(k in t for k in TW_DROP):
        return False
    return any(k in t for k in TW_KEEP)

def _tw_topic(title: str) -> str:
    t = title or ""
    if any(k in t for k in ("擾台", "架次", "戰機", "軍機", "殲")): return "共軍機艦"
    if any(k in t for k in ("軍演", "演習", "演訓", "operation")):   return "軍演"
    if any(k in t for k in ("穿越", "台灣海峽", "航行", "軍艦", "驅逐艦", "航空母艦")): return "海峽航行"
    if "國防部" in t: return "國防部"
    return "台海"

async def fetch_tw_military_news(session: aiohttp.ClientSession) -> list[dict]:
    import urllib.parse, xml.etree.ElementTree as ET
    url = (GNEWS_RSS + "?q=" + urllib.parse.quote(TW_MIL_QUERY)
           + "&hl=zh-TW&gl=TW&ceid=TW:zh-Hant")
    for attempt, backoff in ((1, 4), (2, 8), (3, 0)):
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=25),
                headers={"User-Agent": "Mozilla/5.0 (compatible; warhub/1.0)"},
            ) as resp:
                raw = await resp.read()
            root = ET.fromstring(raw)
            out, seen = [], set()
            for it in root.findall(".//item"):
                title = (it.findtext("title") or "").strip()
                link  = (it.findtext("link") or "").strip()
                pub   = (it.findtext("pubDate") or "").strip()
                src_el = it.find("source")
                source = (src_el.text or "").strip() if src_el is not None else ""
                if not title or not link:
                    continue
                if source and title.endswith(" - " + source):
                    title = title[: -(len(source) + 3)].strip()
                if not _tw_relevant(title):      # 濾掉他戰區（伊朗等）與國內雜訊
                    continue
                key = title[:40]
                if key in seen:
                    continue
                seen.add(key)
                out.append({"title": title, "url": link, "domain": source,
                            "ts": _news_iso(pub), "topic": _tw_topic(title)})
                if len(out) >= 30:
                    break
            out.sort(key=lambda a: a.get("ts") or "", reverse=True)
            out = out[:12]
            if out:
                log.info(f"TW military news: {len(out)} headlines")
                return out
        except Exception as e:
            if backoff:
                await asyncio.sleep(backoff)
            else:
                log.warning(f"TW news failed after retries: {e}")
    try:
        prev = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("tw_news") or []
        if prev:
            for n in prev: n["stale"] = True
            return prev
    except Exception:
        pass
    return []


# ─────────────────────────────────────────────────────────────
# 共機每日官方日報：統計截至06:00，缺值不當零；舊新聞估計隔離保存。
async def fetch_pla_sorties(session: aiohttp.ClientSession) -> dict:
    from pla_official import collect, view
    try:
        history = json.loads(PLA_HISTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        history = {}
    history = await collect(session, history, datetime.now(timezone.utc))
    PLA_HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
    return view(history['days'])


# ─────────────────────────────────────────────────────────────
# 🌾 中國糧食進口監測（鏡像數據：主要出口國對中國出口合計）
# 中國自報 Comtrade 落後 ~18 個月 → 改用出口國「對中出口」當即時代理值
# 免金鑰 public preview 端點；限速嚴 → 逐一請求＋退避，且每日只更新一次
# ─────────────────────────────────────────────────────────────
from trade_availability import should_query as trade_should_query, setup as setup_trade_availability

from trade_quality import preserve_current_coverage
from comtrade_client import weights as comtrade_weights, setup as setup_comtrade
FOOD_EXPORTERS = [("76","巴西"),("842","美國"),("32","阿根廷"),
                  ("36","澳洲"),("124","加拿大"),("804","烏克蘭"),("251","法國")]
FOOD_CMDS = [("1201","大豆"),("1001","小麥"),("1005","玉米")]

def _ym_add(ym: int, d: int) -> int:
    y, m = ym // 100, ym % 100
    i = y * 12 + (m - 1) + d
    return (i // 12) * 100 + (i % 12) + 1

async def _comtrade_month(session, reporter: str, period: int):
    """某出口國該月對中國(156)出口的 {cmd: 淨重kg}；失敗回 None。"""
    if not await trade_should_query(session, reporter, period):
        return None
    params = {"reporterCode": reporter, "flowCode": "X", "partnerCode": "156",
              "cmdCode": "1201,1001,1005", "period": str(period),
              "partner2Code": "0", "motCode": "0"}
    values = await comtrade_weights(session, params)
    return values


async def fetch_food_imports(session: aiohttp.ClientSession) -> dict:
    """
    中國三大主糧（大豆/小麥/玉米）進口的鏡像代理值＋年增率（結構性背景指標）。
    每日只更新一次（Comtrade 限速嚴、月資料變動慢）；其餘時間沿用 data.json 的 food。
    """
    from datetime import timedelta
    prev = {}
    try:
        prev = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("food") or {}
        prev.pop("cache_reused_at", None)
    except Exception:
        pass
    if prev.get("updated_at"):
        try:
            age = (datetime.now(timezone.utc) -
                   datetime.fromisoformat(prev["updated_at"])).total_seconds()
            if prev.get("schema_version") == 2 and not prev.get("stale") and 0 <= age < 22 * 3600:
                log.info("food: fresh (<22h), carried over")
                return {**prev, "cache_reused_at": datetime.now(timezone.utc).isoformat()}
        except Exception:
            pass

    now = datetime.now(timezone.utc)
    cur = now.year * 100 + now.month
    # 找最新有資料的參考月（用美國大豆探路）
    L = None
    for k in range(2, 9):
        p = _ym_add(cur, -k)
        r = await _comtrade_month(session, "842", p)
        await asyncio.sleep(5)
        if r and r.get("1201", 0) > 0:
            L = p; break
    if not L:
        log.warning("food: no reference month found")
        return {**prev, "stale": True} if prev else {}
    L12 = _ym_add(L, -12)

    async def collect(month):
        totals, _, _, coverage = await _food_mirror_total(session, month)
        return totals, coverage
    cur_t, coverage1 = await collect(L)
    prev_t, coverage2 = await collect(L12)
    if not cur_t:
        return {**prev, "stale": True} if prev else {}
    items, breadth = [], 0
    for c, name in FOOD_CMDS:
        a = cur_t[c] / 1e7 if c in cur_t else None
        b = prev_t[c] / 1e7 if c in prev_t else None
        ok1, ok2 = set(coverage1[c]), set(coverage2[c])
        incomplete = ok1 != ok2 or len(ok1) < len(FOOD_EXPORTERS)
        yoy = round((a-b)/b*100,1) if a is not None and b is not None and b>0 and not incomplete else None
        if yoy is not None and yoy >= 15:
            breadth += 1
        items.append({"cmd":c, "name":name, "wan_ton":round(a,1) if a is not None else None,
                      "prev_wan_ton":round(b,1) if b is not None else None, "yoy_pct":yoy,
                      "incomplete":incomplete, "reporter_codes":sorted(ok1), "reporter_codes_prev":sorted(ok2)})
    log.info(f"food: ref={L} soy={items[0]['wan_ton']}萬噸 yoy={items[0]['yoy_pct']} breadth={breadth}")
    result = {
        "schema_version": 2, "updated_at": now.isoformat(),
        "ref_month": f"{L//100}-{L%100:02d}",
        "prev_year_month": f"{L12//100}-{L12%100:02d}",
        "exporters": [n for _, n in FOOD_EXPORTERS],
        "items": items,
        "breadth_up": breadth,
        "note": "出口國鏡像合計（涵蓋範圍有限，缺值不表示中國停止公布）· 月資料約 3–4 月落差 · 結構性背景指標",
    }

    return preserve_current_coverage(prev, result)


# ─────────────────────────────────────────────────────────────
# 🌾 糧食進口「月度歷史」— 近 5 年逐月序列（1/3/5 年趨勢）
#   ≤2024-12：中國海關直報（reporter=中國, partner=全世界，1 呼叫/月，永久快取）
#   ≥2025-01：依既有設定改用鏡像；直報是否可用須另查（主要出口國對中出口合計，7 呼叫/月）
#   每次執行只回填有限筆數，尊重 Comtrade 限速與 12 分鐘工時上限，逐步補齊。
# ─────────────────────────────────────────────────────────────
FOOD_HIST_MONTHS    = 60        # 視窗：近 5 年
CHINA_REPORT_CUTOFF = 202412    # 既有直報／鏡像切換界線，非永久停報證據
HIST_MIRROR_BUDGET  = 3         # 每次最多回填幾個「鏡像」月（每月 7 呼叫）
HIST_CHINA_BUDGET   = 15        # 每次最多回填幾個「中國直報」月（每月 1 呼叫）

async def _comtrade_china_import(session, period: int):
    """中國該月自全世界進口三主糧 {cmd: netWgt kg}；失敗回 None。"""
    if not await trade_should_query(session, "156", period):
        return None
    params = {"reporterCode": "156", "flowCode": "M", "partnerCode": "0",
              "cmdCode": "1201,1001,1005", "period": str(period),
              "partner2Code": "0", "motCode": "0"}
    values = await comtrade_weights(session, params)
    return values


async def _food_mirror_total(session, month: int):
    """主要出口國該月對中出口三主糧合計 {cmd: netWgt kg}, ok=成功國數, us=美國(842)部分。"""
    tot = {}; ok = 0; us = None; coverage = {c: [] for c, _ in FOOD_CMDS}
    for rep, _ in FOOD_EXPORTERS:
        r = await _comtrade_month(session, rep, month)
        await asyncio.sleep(3)
        if r:
            ok += 1
            for c, _ in FOOD_CMDS:
                if r.get(c) is not None:
                    tot[c] = tot.get(c, 0) + r[c]
                    coverage[c].append(rep)
            if rep == "842":            # 美國：另存一份供「美國佔比」計算
                us = r
    return tot, ok, us, coverage

async def fetch_food_history(session: aiohttp.ClientSession) -> list:
    store = {}
    try:
        raw = json.loads(FOOD_HISTORY_FILE.read_text(encoding="utf-8"))
        store = (raw.get("months") if isinstance(raw, dict) else {}) or {}
    except Exception:
        store = {}

    now = datetime.now(timezone.utc)
    cur = now.year * 100 + now.month
    targets = [_ym_add(cur, -k) for k in range(1, FOOD_HIST_MONTHS + 1)]
    def key(ym): return f"{ym // 100}-{ym % 100:02d}"

    missing_mirror = [ym for ym in targets if ym > CHINA_REPORT_CUTOFF and key(ym) not in store]
    missing_china  = [ym for ym in targets if ym <= CHINA_REPORT_CUTOFF and key(ym) not in store]
    # 最近一個已存鏡像月也重抓一次（月資料會回修）
    stored_mirror = sorted([ym for ym in targets
                            if ym > CHINA_REPORT_CUTOFF and key(ym) in store], reverse=True)
    refresh = stored_mirror[:1]
    # 已存但缺「美國佔比」欄位的鏡像月 → 逐步回填 us_*（供美國佔比檢視）
    missing_us = [ym for ym in stored_mirror if "us_soy" not in (store.get(key(ym)) or {})]

    try:
        # 先補最近的鏡像月（使用者最先想看「近一年」），再補中國直報深歷史
        for ym in sorted(set(missing_mirror + refresh + missing_us), reverse=True)[:HIST_MIRROR_BUDGET]:
            tot, ok, us, coverage = await _food_mirror_total(session, ym)
            if ok:
                rec = {"soy": round(tot["1201"] / 1e7, 1) if tot.get("1201") is not None else None,
                       "wheat": round(tot["1001"] / 1e7, 1) if tot.get("1001") is not None else None,
                       "corn": round(tot["1005"] / 1e7, 1) if tot.get("1005") is not None else None, "src": "mirror", "schema_version":2, "coverage":coverage}
                if us is not None:      # 美國該月對中出口（萬噸）→ 前台算佔比
                    rec["us_soy"]   = round(us["1201"] / 1e7, 1) if us.get("1201") is not None else None
                    rec["us_wheat"] = round(us["1001"] / 1e7, 1) if us.get("1001") is not None else None
                    rec["us_corn"]  = round(us["1005"] / 1e7, 1) if us.get("1005") is not None else None
                from trade_quality import preserve_food_coverage
                store[key(ym)] = preserve_food_coverage(store.get(key(ym), {}), rec)
        for ym in sorted(missing_china, reverse=True)[:HIST_CHINA_BUDGET]:
            r = await _comtrade_china_import(session, ym)
            await asyncio.sleep(3)
            if r:
                store[key(ym)] = {"soy": round(r["1201"] / 1e7, 1) if r.get("1201") is not None else None,
                                  "wheat": round(r["1001"] / 1e7, 1) if r.get("1001") is not None else None,
                                  "corn": round(r["1005"] / 1e7, 1) if r.get("1005") is not None else None, "src": "china", "schema_version":2}
    except Exception as e:
        log.warning(f"food history backfill error: {e}")

    keep = {key(ym) for ym in targets}
    store = {k: v for k, v in store.items() if k in keep}
    try:
        FOOD_HISTORY_FILE.write_text(json.dumps({"months": store}, ensure_ascii=False),
                                     encoding="utf-8")
    except Exception as e:
        log.warning(f"food history write error: {e}")

    series = [{"ym": k, **store[k]} for k in sorted(store.keys())]
    remaining = len([ym for ym in targets if key(ym) not in store])
    log.info(f"food history: {len(store)}/{len(targets)} months filled, {remaining} remaining")
    return series


# ─────────────────────────────────────────────────────────────
# ⚙️ 戰略物資進口監測（軍工必需、中國高度依賴進口的原物料）
#   方法同糧食：既有直報／鏡像切換界線，非永久停報證據 → 用「主要出口國對中出口」鏡像加總。
#   觀察「異常高」（突然囤積＝可能備戰）或「異常低」（可能改用儲備、降低國際牽制）。
#   石油刻意不納入：中國最大油源（俄、沙、伊拉克）皆不報 Comtrade，鏡像抓不到。
# ─────────────────────────────────────────────────────────────
STRAT_MATERIALS = [
    {"cmd": "4001", "name": "天然橡膠", "use": "輪胎・密封件",
     "exp": [("764", "泰國"), ("360", "印尼"), ("458", "馬來西亞"), ("704", "越南")],
     "hi": "輪胎、履帶、密封件等軍需橡膠需求突增，可能擴大車輛與裝備生產",
     "lo": "轉用戰備儲備或民用需求萎縮，須留意產線與經濟訊號"},
    {"cmd": "2604", "name": "鎳礦砂", "use": "特殊鋼・超合金",
     "exp": [("608", "菲律賓"), ("360", "印尼"), ("36", "澳洲")],
     "hi": "不鏽鋼、噴射引擎超合金、電池用鎳需求升高，指向軍工/國防產能擴張",
     "lo": "改用庫存或冶煉調整，也可能反映製造業放緩"},
    {"cmd": "2610", "name": "鉻礦砂", "use": "裝甲鋼・不鏽鋼",
     "exp": [("710", "南非"), ("792", "土耳其"), ("398", "哈薩克")],
     "hi": "裝甲鋼、槍砲耐蝕鋼需求升高，是典型的軍備擴張訊號",
     "lo": "改用儲備或不鏽鋼需求下滑"},
    {"cmd": "2601", "name": "鐵礦砂", "use": "鋼鐵（戰爭核心）",
     "exp": [("36", "澳洲"), ("76", "巴西"), ("710", "南非"), ("699", "印度")],
     "hi": "鋼鐵產能全開（造艦、彈藥、基建），強烈的備戰/擴產訊號",
     "lo": "經濟走弱，或改用國內礦與儲備、降低海運遭封鎖的曝險（戰前也可能出現）"},
]

for material in STRAT_MATERIALS:
    material['hi'] = '進口高於比較期；可能涉及民用需求、價格、庫存與申報時間，原因待查。'
    material['lo'] = '進口低於比較期；可能涉及替代來源、需求與申報時間，不能推定動用戰備儲備。'

async def _comtrade_one(session, reporter: str, cmd: str, period: int):
    """某出口國該月對中國(156)出口某 HS 商品的淨重(kg)；失敗回 None。"""
    if not await trade_should_query(session, reporter, period):
        return None
    params = {"reporterCode": reporter, "flowCode": "X", "partnerCode": "156",
              "cmdCode": cmd, "period": str(period), "partner2Code": "0", "motCode": "0"}
    values = await comtrade_weights(session, params)
    return values.get(cmd) if values is not None else None


async def fetch_strategic_imports(session: aiohttp.ClientSession) -> dict:
    """中國戰略物資（橡膠/鎳/鉻/鐵礦）鏡像進口量＋年增率＋異常旗標。每日更新一次。"""
    prev = {}
    try:
        prev = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("strat") or {}
        prev.pop("cache_reused_at", None)
    except Exception:
        pass
    if prev.get("updated_at"):
        try:
            age = (datetime.now(timezone.utc) -
                   datetime.fromisoformat(prev["updated_at"])).total_seconds()
            if prev.get("schema_version") == 2 and not prev.get("stale") and 0 <= age < 22 * 3600:
                log.info("strat: fresh (<22h), carried over")
                return {**prev, "cache_reused_at": datetime.now(timezone.utc).isoformat()}
        except Exception:
            pass

    now = datetime.now(timezone.utc)
    cur = now.year * 100 + now.month
    # 用鐵礦砂（澳洲，量大且穩定回報）探最新有資料的參考月
    L = None
    for k in range(2, 9):
        p = _ym_add(cur, -k)
        v = await _comtrade_one(session, "36", "2601", p)
        await asyncio.sleep(3)
        if v and v > 0:
            L = p; break
    if not L:
        log.warning("strat: no reference month found")
        return {**prev, "stale": True} if prev else {}
    L12 = _ym_add(L, -12)

    async def collect(cmd, exps, month):
        tot, ok = 0, set()
        for rep, _ in exps:
            v = await _comtrade_one(session, rep, cmd, month)
            await asyncio.sleep(3)
            if v is not None:
                ok.add(rep)
                tot += v
        return tot, ok

    items = []
    for m in STRAT_MATERIALS:
        cur_t, ok1 = await collect(m["cmd"], m["exp"], L)
        prev_t, ok0 = await collect(m["cmd"], m["exp"], L12)
        if not ok1:
            items.append({"cmd": m["cmd"], "name": m["name"], "use": m["use"], "wan_ton": None, "prev_wan_ton": None, "yoy_pct": None, "anomaly": "partial", "incomplete": True, "reporters": 0, "reporters_prev": len(ok0), "hi": m["hi"], "lo": m["lo"]})
            continue
        a, b = cur_t / 1e7, prev_t / 1e7          # 萬噸
        yoy = round((a - b) / b * 100, 1) if b > 0 else None
        # 近月「出口國回推」常還沒收齊：本月回報的出口國數比去年同月少時，
        # 低值多半是資料未齊（非真下滑）→ 標為 partial（資料待補），避免誤判「異常低」。
        incomplete = ok1 != ok0 or len(ok1) < len(m["exp"])
        if incomplete: yoy = None
        anomaly = ""
        if yoy is not None:
            if yoy >= 25: anomaly = "high"
            elif yoy <= -25: anomaly = "low"
        if incomplete and anomaly == "low":
            anomaly = "partial"
        items.append({"cmd": m["cmd"], "name": m["name"], "use": m["use"],
                      "wan_ton": round(a, 1), "prev_wan_ton": round(b, 1),
                      "yoy_pct": yoy, "anomaly": anomaly,
                      "reporters": len(ok1), "reporters_prev": len(ok0), "reporter_codes": sorted(ok1), "reporter_codes_prev": sorted(ok0), "incomplete": incomplete,
                      "hi": m["hi"], "lo": m["lo"]})
    if not items:
        return {**prev, "stale": True} if prev else {}
    log.info(f"strat: ref={L} materials={len(items)}")
    result = {
        "schema_version": 2, "updated_at": now.isoformat(),
        "ref_month": f"{L // 100}-{L % 100:02d}",
        "prev_year_month": f"{L12 // 100}-{L12 % 100:02d}",
        "items": items,
        "note": "出口國鏡像合計（涵蓋範圍有限，缺值不表示中國停止公布）· 月資料約 3–4 月落差 · 單月僅供參考、看趨勢 · 抓不到經俄/伊等不通報管道",
    }

    return preserve_current_coverage(prev, result)


# 戰略物資「月度」歷史（近 3 年逐月，供前端畫趨勢、觀察變動）
STRAT_HISTORY_FILE = DATA_DIR / "strat_history.json"
STRAT_HIST_MONTHS  = 36
STRAT_CHINA_CUTOFF = 202412
STRAT_HIST_MIRROR_BUDGET = 2      # 每次回填幾個「鏡像」月（每月約 14 呼叫）
STRAT_HIST_CHINA_BUDGET  = 12     # 每次回填幾個「中國直報」月（每月 1 呼叫，批次 4 個 HS）

async def _comtrade_china_strat(session, period: int):
    """中國該月自全世界進口 4 項戰略物資 {cmd: netWgt kg}；失敗回 None。"""
    cmds = ",".join(m["cmd"] for m in STRAT_MATERIALS)
    if not await trade_should_query(session, "156", period):
        return None
    params = {"reporterCode": "156", "flowCode": "M", "partnerCode": "0",
              "cmdCode": cmds, "period": str(period), "partner2Code": "0", "motCode": "0"}
    values = await comtrade_weights(session, params)
    return values


async def fetch_strategic_history(session: aiohttp.ClientSession) -> list:
    """近 3 年逐月戰略物資進口（萬噸）。≤2024-12 中國直報（批次、便宜），≥2025 鏡像。逐步回填。"""
    store = {}
    try:
        raw = json.loads(STRAT_HISTORY_FILE.read_text(encoding="utf-8"))
        store = (raw.get("months") if isinstance(raw, dict) else {}) or {}
    except Exception:
        store = {}
    now = datetime.now(timezone.utc)
    cur = now.year * 100 + now.month
    targets = [_ym_add(cur, -k) for k in range(1, STRAT_HIST_MONTHS + 1)]
    def key(ym): return f"{ym // 100}-{ym % 100:02d}"
    cmds = [m["cmd"] for m in STRAT_MATERIALS]

    def incomplete(ym):
        rec = store.get(key(ym), {})
        if rec.get("schema_version") != 2:
            return True
        if ym <= STRAT_CHINA_CUTOFF:
            return any(rec.get(c) is None for c in cmds)
        return any(rec.get(m["cmd"]) is None or
                   set(rec.get("coverage", {}).get(m["cmd"], [])) != {r for r, _ in m["exp"]}
                   for m in STRAT_MATERIALS)

    # Rotate all incomplete months, including successful but partial responses.
    # The second slot still refreshes the newest month; budgets/cadence are unchanged.
    retry_order = lambda ym: (store.get(key(ym), {}).get("recheck_attempted_at", ""),
                                 2 if key(ym) not in store else
                                 0 if store[key(ym)].get("schema_version") != 2 else 1, -ym)
    mirror = sorted((ym for ym in targets if ym > STRAT_CHINA_CUTOFF), reverse=True)
    pending = sorted((ym for ym in mirror if incomplete(ym)), key=retry_order)
    selected = pending[:1] + [ym for ym in mirror[:1] + pending if ym not in pending[:1]]
    selected = list(dict.fromkeys(selected))
    missing_china = sorted((ym for ym in targets if ym <= STRAT_CHINA_CUTOFF and incomplete(ym)),
                           key=retry_order)

    try:
        for ym in selected[:STRAT_HIST_MIRROR_BUDGET]:
            rec = {"src": "mirror", "schema_version":2, "coverage":{},
                   "recheck_attempted_at": now.isoformat()}
            previous = store.get(key(ym), {})
            any_ok = False
            for m in STRAT_MATERIALS:
                tot = 0; reporters = []
                for rep, _ in m["exp"]:
                    v = await _comtrade_one(session, rep, m["cmd"], ym)
                    await asyncio.sleep(3)
                    if v is not None:
                        tot += v; any_ok = True; reporters.append(rep)
                rec[m["cmd"]] = round(tot / 1e7, 1) if reporters else None
                rec["coverage"][m["cmd"]] = reporters
            if previous.get("schema_version") == 2:
                for c in cmds:
                    old_coverage = set(previous.get("coverage", {}).get(c, []))
                    if previous.get(c) is not None and (rec[c] is None or
                            not old_coverage.issubset(set(rec["coverage"][c]))):
                        # Keep the whole earlier observation; never add overlapping aggregates.
                        rec[c] = previous[c]
                        rec["coverage"][c] = sorted(old_coverage)
            if any_ok or previous.get("schema_version") == 2:
                store[key(ym)] = rec
            else:
                store[key(ym)] = {**previous, "recheck_attempted_at": now.isoformat()}
        for ym in missing_china[:STRAT_HIST_CHINA_BUDGET]:
            d = await _comtrade_china_strat(session, ym)
            await asyncio.sleep(3)
            previous = store.get(key(ym), {})
            if d:
                rec = {"src": "china", "schema_version":2, "recheck_attempted_at": now.isoformat()}
                for c in cmds:
                    rec[c] = (round(d[c] / 1e7, 1) if d.get(c) is not None else
                              previous.get(c) if previous.get("schema_version") == 2 else None)
                store[key(ym)] = rec
            else:
                store[key(ym)] = {**previous, "recheck_attempted_at": now.isoformat()}
    except Exception as e:
        log.warning(f"strat history backfill error: {e}")

    keep = {key(ym) for ym in targets}
    store = {k: v for k, v in store.items() if k in keep}
    try:
        STRAT_HISTORY_FILE.write_text(json.dumps({"months": store}, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning(f"strat history write error: {e}")
    series = [{"ym": k, **store[k]} for k in sorted(store.keys())]
    remaining = sum(incomplete(ym) for ym in targets)
    log.info(f"strat history: {len(store)}/{len(targets)} months tracked, {remaining} incomplete")
    return series


# ─────────────────────────────────────────────────────────────
# 🇺🇸→🇨🇳 USDA FAS ESR — 美國對中國每週穀物出口銷售（最即時，需 API key）
# 需 GitHub Secret USDA_FAS_API_KEY；未設定則自動略過
# ─────────────────────────────────────────────────────────────
USDA_ESR = "https://api.fas.usda.gov/api/esr"
USDA_WANT = {"Soybeans": "大豆", "Wheat": "小麥", "Corn": "玉米"}

async def _usda_get(session, path, key):
    try:
        async with session.get(USDA_ESR + path,
                headers={"X-Api-Key": key, "Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=25)) as r:
            if r.status != 200:
                log.warning(f"USDA {path} -> HTTP {r.status}")
                return None
            return json.loads(await r.text())
    except Exception as e:
        log.warning(f"USDA {path} failed: {e}")
        return None

async def fetch_usda_esr(session: aiohttp.ClientSession) -> dict | None:
    import os
    from usda import assemble
    key = (os.environ.get("USDA_FAS_API_KEY") or "").strip()
    if not key:
        return None
    prev = {}
    try:
        prev = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("usda") or {}
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(prev["updated_at"])).total_seconds()
        if prev.get("schema_version") == 2 and not prev.get("stale") and 0 <= age < 6*3600:
            return prev
    except (OSError, ValueError, KeyError, TypeError):
        pass
    commodities, countries, releases = await asyncio.gather(
        _usda_get(session, "/commodities", key), _usda_get(session, "/countries", key),
        _usda_get(session, "/datareleasedates", key))
    if not all(isinstance(v, list) and v for v in (commodities, countries, releases)):
        return {**prev, "stale": True} if prev.get("schema_version") == 2 else None
    china = next((c.get("countryCode") for c in countries if "china" in c.get("countryName", "").lower()
                  and not any(x in c.get("countryName", "").lower() for x in ("hong", "taiwan", "macau"))), None)
    if china is None:
        return None
    items, hist = [], {}
    today = datetime.now(timezone.utc).date().isoformat()
    for nm, zh in USDA_WANT.items():
        exact = "all wheat" if nm == "Wheat" else nm.lower()
        cc = next((c.get("commodityCode") for c in commodities if c.get("commodityName", "").strip().lower() == exact), None)
        advertised = [r for r in releases if r.get("commodityCode") == cc and r.get("marketYear")
                      and r.get("marketYearStart", "9999")[:10] <= today]
        release = max(advertised, key=lambda r:r.get("marketYearStart", "")) if advertised else None
        records = await _usda_get(session, f"/exports/commodityCode/{cc}/countryCode/{china}/marketYear/{release['marketYear']}", key) if release else None
        item, rows = assemble(zh, cc, release, records)
        items.append(item)
        hist[{"Soybeans":"soy", "Wheat":"wheat", "Corn":"corn"}[nm]] = rows
    weeks = [i["week"] for i in items if i.get("week")]
    return {"schema_version":2, "updated_at":datetime.now(timezone.utc).isoformat(),
            "week_ending":max(weeks) if weeks else None, "items":items, "hist":hist,
            "note":"USDA 美國對中國出口銷售；每商品依官方行銷年度查詢。當年度與下一年度淨銷售分列，非總進口。"}


# ─────────────────────────────────────────────────────────────
# USGS — 核試驗場周邊地震監測（核試驗 = 淺層人工地震特徵）
# ─────────────────────────────────────────────────────────────
async def fetch_nuclear_seismic(session: aiohttp.ClientSession) -> dict:
    """查詢過去 72h 各核試驗場 150km 內 M2.5+ 地震。正常應為 0。"""
    from datetime import timedelta
    start = (datetime.now(timezone.utc) - timedelta(hours=72)).strftime("%Y-%m-%dT%H:%M:%S")
    sites_out = []
    total = 0
    for site in NUCLEAR_TEST_SITES:
        params = {
            "format": "geojson", "starttime": start, "minmagnitude": "2.5",
            "latitude": str(site["lat"]), "longitude": str(site["lon"]),
            "maxradiuskm": "150",
        }
        try:
            async with session.get(
                USGS_API, params=params,
                timeout=aiohttp.ClientTimeout(total=15),
                headers={"User-Agent": USER_AGENT},
            ) as resp:
                resp.raise_for_status()
                data = await resp.json()
            events = []
            for f in (data.get("features") or [])[:5]:
                p = f.get("properties") or {}
                g = (f.get("geometry") or {}).get("coordinates") or [None, None, None]
                events.append({
                    "mag": p.get("mag"), "place": p.get("place"),
                    "time": p.get("time"), "depth_km": g[2],
                })
            count = data.get("metadata", {}).get("count", len(events))
            total += count
            sites_out.append({**{k: site[k] for k in ("key", "name")},
                              "count": count, "events": events})
        except Exception as e:
            log.warning(f"USGS {site['key']} failed: {e}")
            sites_out.append({**{k: site[k] for k in ("key", "name")},
                              "count": None, "events": []})
    log.info(f"USGS nuclear seismic: {total} events near test sites (72h)")
    return {"sites": sites_out, "total_72h": total if all(s["count"] is not None for s in sites_out) else None, "window_hours": 72}


# ─────────────────────────────────────────────────────────────
# Wikipedia — 公眾焦慮指數（戰爭條目瀏覽量 vs 30 日基準）
# ─────────────────────────────────────────────────────────────
async def fetch_wikipedia_anxiety(session: aiohttp.ClientSession) -> dict:
    from datetime import timedelta
    now = datetime.now(timezone.utc)
    end   = (now - timedelta(days=1)).strftime("%Y%m%d") + "00"   # 資料延遲 ~1 天
    start = (now - timedelta(days=31)).strftime("%Y%m%d") + "00"

    async def one(title: str):
        url = f"{WIKI_PV_API}/{title}/daily/{start}/{end}"
        try:
            async with session.get(
                url, timeout=aiohttp.ClientTimeout(total=15),
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            ) as resp:
                resp.raise_for_status()
                data = await resp.json()
            views = [it["views"] for it in data.get("items", [])]
            if len(views) < 10:
                return None
            latest = sum(views[-2:]) / 2                     # 最近 2 天平均
            base_v = sorted(views[:-2])
            baseline = base_v[len(base_v) // 2] or 1        # 前 28 天中位數
            return {"title": title, "latest": round(latest),
                    "baseline": baseline,
                    "ratio": round(latest / baseline, 2)}
        except Exception as e:
            log.warning(f"Wiki pageviews {title} failed: {e}")
            return None

    pages = [p for p in await asyncio.gather(*(one(t) for t in WIKI_ANXIETY_PAGES)) if p]
    if not pages:
        return {}
    mean_ratio = sum(p["ratio"] for p in pages) / len(pages)
    # ratio 1.0（正常）≈ 25 分；2 倍 ≈ 50；4 倍以上 → 100
    score = round(min(100.0, mean_ratio * 25), 1)
    top = max(pages, key=lambda p: p["ratio"])
    log.info(f"Wiki anxiety: score={score} mean_ratio={mean_ratio:.2f} top={top['title']} x{top['ratio']}")
    return {"score": score, "mean_ratio": round(mean_ratio, 2), "pages": pages}


# ─────────────────────────────────────────────────────────────
# FAA NOTAM — 衝突區 FIR 領空限制/關閉監測
# ─────────────────────────────────────────────────────────────
async def fetch_notams(session: aiohttp.ClientSession) -> dict:
    """
    查詢各地區 FIR 的有效 NOTAM，統計警戒類（限制/危險/關閉）數量。
    回傳 {region_key: {firs, total, danger, closure, score}}
    """
    # 上一輪數值作為 fallback（非官方端點偶發 503）
    prev = {}
    try:
        prev = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("notams") or {}
    except Exception:
        pass

    token = os.environ.get("NOTAC_API_KEY", "").strip()
    if token:
        from notac_client import collect_regions
        return await collect_regions(session, token, dict(source_region_order(REGION_FIRS)), prev,
                                     NOTAM_DANGER_RE, NOTAM_CLOSURE_RE,
                                     os.environ.get("WARHUB_SOURCE_ARCHIVE_DIR"), incremental=True)

    from gdelt_quality import cooldown_active, cooldown_deadline
    if cooldown_active(prev):
        return {key: {**row, "stale": True} for key, row in prev.items()}
    cooldown = None

    headers = {
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"),
        "Accept": "application/json, text/javascript, */*; q=0.01",
        "X-Requested-With": "XMLHttpRequest",
        "Origin": "https://notams.aim.faa.gov",
        "Referer": "https://notams.aim.faa.gov/notamSearch/nsapp.html",
    }

    out = {}
    async def collect():
        nonlocal cooldown
        first_request = True
        for key, firs in source_region_order(REGION_FIRS):
            total = danger = 0
            closure = False
            ok = 0
            for fir in firs:
                if not first_request:
                    await asyncio.sleep(1.5)
                first_request = False
                for attempt in (1, 2):
                    try:
                        async with session.post(
                            NOTAM_API,
                            data={"searchType": "0", "designatorsForLocation": fir},
                            timeout=aiohttp.ClientTimeout(total=20),
                            headers=headers,
                        ) as resp:
                            if resp.status in (401, 403, 429):
                                cooldown = cooldown_deadline(getattr(resp, "headers", {}))
                                raise SourceBackoff(f"HTTP {resp.status}")
                            resp.raise_for_status()
                            data = await resp.json(content_type=None)
                        if not isinstance(data.get("notamList"), list):
                            raise ValueError("missing notamList")
                        notams = data["notamList"]
                        ok += 1
                        total += len(notams)
                        for n in notams:
                            msg = (n.get("icaoMessage") or "") + " " + (n.get("traditionalMessage") or "")
                            if NOTAM_DANGER_RE.search(msg):
                                danger += 1
                            if NOTAM_CLOSURE_RE.search(msg):
                                closure = True
                        break
                    except SourceBackoff:
                        raise
                    except Exception as e:
                        if attempt == 2:
                            log.warning(f"NOTAM {fir} failed: {e}")
                        else:
                            await asyncio.sleep(5)
            if ok == len(firs):
                score = min(100.0, danger * 8 + (40 if closure else 0))
                out[key] = {"observed_at": datetime.now(timezone.utc).isoformat(), "firs": firs, "total": total, "danger": danger,
                            "closure": closure, "score": round(score, 1)}
            elif key in prev:
                out[key] = {**prev[key], "stale": True}

    try:
        await asyncio.wait_for(collect(), timeout=NOTAM_BUDGET_SECONDS)
    except (TimeoutError, SourceBackoff) as exc:
        log.warning("fetch_notams: stopped within source budget (%s); missing regions remain stale", type(exc).__name__)
    for key in REGION_FIRS:
        if key not in out and key in prev:
            out[key] = {**prev[key], "stale": True}

    if cooldown:
        for key in REGION_FIRS:
            out.setdefault(key, {"stale": True})["cooldown_until"] = cooldown

    fresh = sum(1 for v in out.values() if not v.get("stale"))
    dangers = {k: v.get("danger") for k, v in out.items()}
    log.info(f"NOTAM: {fresh}/{len(REGION_FIRS)} fresh ({len(out) - fresh} carried), danger={dangers}")
    return out


# ─────────────────────────────────────────────────────────────
# BestTime — Pentagon 周邊酒吧即時人流（反向披薩指數）
# 酒吧下班後「該忙卻異常冷清」= 幕僚沒去喝酒、留守加班
# ─────────────────────────────────────────────────────────────
def besttime_et_hour() -> int | None:
    if ZoneInfo is None:
        return None
    try:
        return datetime.now(ZoneInfo("America/New_York")).hour
    except Exception:
        return None


async def _besttime_error_message(resp, key: str) -> str | None:
    """BestTime 錯誤回應的說明文字（最多 200 字；不含 API key）。讀不到就回 None。"""
    try:
        raw = (await resp.text())[:2000]
    except Exception:
        return None
    try:
        body = json.loads(raw)
        text = body.get("message") or body.get("status") or raw if isinstance(body, dict) else raw
    except ValueError:
        text = raw
    text = " ".join(str(text).split())
    if key:
        text = text.replace(key, "***")
    return text[:200] or None


async def besttime_live(session: aiohttp.ClientSession, key: str, venue: dict) -> dict:
    """單一場地的 BestTime 即時人流；失敗或無即時值時 live_busyness=None（不代表未營業）。"""
    params = {"api_key_private": key, "venue_name": venue["name"],
              "venue_address": venue["address"]}
    try:
        async with session.post(
            BESTTIME_API, params=params,
            timeout=aiohttp.ClientTimeout(total=25),
            headers={"User-Agent": USER_AGENT},
        ) as resp:
            if resp.status != 200:
                message = await _besttime_error_message(resp, key)
                log.warning(f"BestTime {venue['name']} HTTP {resp.status}: {message}")
                return {"name":venue["name"], "live_available":False, "live_busyness":None,
                        "error":True, "http_status":resp.status, "error_message":message}
            data = await resp.json(content_type=None)
            if not isinstance(data,dict) or not isinstance(data.get('analysis'),dict):
                return {"name":venue["name"], "live_available":False, "live_busyness":None,
                        "error":True, "failure_type":"invalid_schema"}
        an = data.get("analysis") or {}
        info = data.get("venue_info") or {}
        live_ok = an.get("venue_live_busyness_available") is True
        return {
            "name": venue["name"],
            "live_available": live_ok,
            "live_busyness": an.get("venue_live_busyness") if live_ok else None,
            "forecasted": an.get("venue_forecasted_busyness"),
            "delta": an.get("venue_live_forecasted_delta") if live_ok else None,
            "open": info.get("venue_open"),
            "venue_lat": info.get("venue_lat"),
            "venue_lng": info.get("venue_lon", info.get("venue_lng")),
            "venue_address": info.get("venue_address"),
        }
    except Exception as e:
        log.warning(f"BestTime {venue['name']} failed: {type(e).__name__}")
        return {"name": venue["name"], "live_available": False, "live_busyness": None,
                "forecasted": None, "delta": None, "open": None, "error": True}


async def fetch_pizza_feed(session) -> dict:
    """Main public popular-times feed (free, one request per run); {} on any failure."""
    try:
        async with session.get(PIZZA_FEED_API, timeout=aiohttp.ClientTimeout(total=15),
                               headers={"User-Agent": USER_AGENT, "Accept": "application/json"}) as resp:
            resp.raise_for_status()
            return await resp.json()
    except Exception as e:
        log.warning(f"Pizza feed failed: {type(e).__name__}")
        return {}


APIFY_ACTOR = "compass~crawler-google-places"   # Apify's own Google Maps actor (scraperlink hit its free cap on 2026-12-01)
# Paid runs follow the pizza theory: Washington's after-work evening matters most. One compass run for the
# six pizza shops costs about $0.036, so the $5 monthly free credit covers about four runs a day.
APIFY_SLOTS_ET = (18, 20, 22, 0)                  # Washington hours that get one run each
APIFY_SLOT_GAP = timedelta(minutes=90)            # never two runs in the same slot
APIFY_MONTHLY_RUNS = 120                          # ≈ $4.3 of the $5 free credit (4 slots × 30 days)
VENUE_HOURS_REFRESH = timedelta(days=30)          # opening hours are saved from the run about once a month
# Spending guard on top of the run cap, from the real Apify bill that collection_watchdog reads (free endpoint)
# into data/watchdog.json. Spending is paced against a straight line to APIFY_BUDGET_PACE of the monthly limit
# (plus a small early-month allowance); while ahead of it only the late-night slots run, because a late-night
# crowd counts most (pizza_traffic.WINDOW_WEIGHT). At APIFY_BUDGET_STOP of the limit no run is sent.
APIFY_PRIORITY_SLOTS_ET = (22, 0)
APIFY_BUDGET_PACE = 0.9
APIFY_BUDGET_ALLOWANCE = 0.25                     # USD, so the first days of a month are not judged on one run
APIFY_BUDGET_STOP = 0.95
WATCHDOG_FILE = DATA_DIR / "watchdog.json"


def apify_budget(now: datetime, reading: dict | None) -> dict | None:
    """Month-to-date Apify spend vs. pace: {used_usd, limit_usd, pace_usd, projected_usd, mode, checked_at}.
    mode: 'normal' (all slots), 'saving' (late-night slots only) or 'stop' (no run). None without a
    reading from this month; the run cap (APIFY_MONTHLY_RUNS) still applies then."""
    import calendar
    reading = reading or {}
    used, limit = reading.get("used_usd"), reading.get("limit_usd")
    try:
        checked = datetime.fromisoformat(str(reading.get("checked_at")).replace("Z", "+00:00"))
    except ValueError:
        return None
    if not (isinstance(used, (int, float)) and isinstance(limit, (int, float)) and limit > 0 and checked.tzinfo):
        return None
    if checked.astimezone(timezone.utc).strftime("%Y-%m") != now.strftime("%Y-%m"):
        return None
    days = calendar.monthrange(now.year, now.month)[1]
    elapsed = (now - now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)).total_seconds() / 86400
    pace = APIFY_BUDGET_PACE * limit * elapsed / days + APIFY_BUDGET_ALLOWANCE
    mode = "stop" if used >= APIFY_BUDGET_STOP * limit else "saving" if used > pace else "normal"
    return {"used_usd": round(used, 3), "limit_usd": round(limit, 2), "pace_usd": round(pace, 2),
            "projected_usd": round(used * days / max(elapsed, 2), 2), "mode": mode,
            "checked_at": checked.isoformat()}


def watchdog_usage() -> dict | None:
    try:
        return (json.loads(WATCHDOG_FILE.read_text(encoding="utf-8")) or {}).get("apify_usage")
    except (OSError, ValueError, AttributeError):
        return None


def apify_slot(now: datetime, last: datetime | None) -> tuple[bool, str]:
    """(due, window): a paid run is due once per Washington slot hour (APIFY_SLOTS_ET), never twice within
    APIFY_SLOT_GAP; any other hour is 'off_slot' and makes no request."""
    from zoneinfo import ZoneInfo
    if now.astimezone(ZoneInfo("America/New_York")).hour not in APIFY_SLOTS_ET:
        return False, "off_slot"
    if last and last.tzinfo and now - last < APIFY_SLOT_GAP:
        return False, "slot_done"
    return True, "slot"


def venue_hours_due(store: dict, now: datetime) -> bool:
    try:
        at = datetime.fromisoformat(str(store.get("fetched_at")).replace("Z", "+00:00"))
    except ValueError:
        return True
    return not at.tzinfo or store.get("source") != "Google Maps via Apify" or now - at >= VENUE_HOURS_REFRESH


async def fetch_popular_times(session: aiohttp.ClientSession, previous: dict) -> dict:
    """
    Google popular times for the 6 pizza shops in one Apify run (compass actor, place IDs from
    data/venue_hours.json; the 4 bars are left out to stay inside the free credit).
    Returns {"entries": {display name: feed-style entry}, "usage": …}.
    Budget: one run per Washington slot hour (apify_slot: 18, 20, 22 and 0 o'clock) and APIFY_MONTHLY_RUNS
    per UTC month for this actor; a skipped or failed run reuses the previous entries, whose live values
    then age out after 90 minutes (FEED_MAX_AGE). An HTTP 200 with no usable items is an error ('empty' or
    'unmatched'), never a normal reading. About once a month the run's opening hours are saved to
    data/venue_hours.json.
    """
    from pizza_traffic import apify_entries
    from venue_hours import load as load_hours, apply_apify_hours, save as save_hours
    now = datetime.now(timezone.utc)
    prev = (previous or {}).get("popular_times") or {}
    usage = dict(prev.get("usage") or {})
    month = now.strftime("%Y-%m")
    if usage.get("month") != month or usage.get("actor") != APIFY_ACTOR:
        usage = {"month": month, "runs": 0, "actor": APIFY_ACTOR}
    reuse = {"entries": prev.get("entries") or {}, "usage": usage, "fetched_at": prev.get("fetched_at"),
             **{k: prev[k] for k in ("attempted_at", "error", "errors_in_row", "first_error_at") if prev.get(k) is not None}}
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if not token:
        return {**reuse, "skipped": "no_token"}
    tried = []
    for key in ("fetched_at", "attempted_at"):   # a failed paid attempt also uses up its slot
        try:
            t = datetime.fromisoformat(str(prev.get(key)).replace("Z", "+00:00"))
            if t.tzinfo:
                tried.append(t)
        except ValueError:
            pass
    last = max(tried) if tried else None
    hours_store = load_hours()
    due, window = apify_slot(now, last)
    reuse["window"] = window
    budget = apify_budget(now, watchdog_usage())
    if budget:
        reuse["budget"] = budget
    if not due:
        return {**reuse, "skipped": window}
    if usage.get("runs", 0) >= APIFY_MONTHLY_RUNS:
        log.warning(f"Apify monthly cap reached ({usage['runs']} runs in {month}); reusing last popular times")
        return {**reuse, "skipped": "monthly_cap"}
    if budget and budget["mode"] == "stop":
        log.warning(f"Apify spend ${budget['used_usd']} of ${budget['limit_usd']}: no run until next month")
        return {**reuse, "skipped": "budget_stop"}
    from zoneinfo import ZoneInfo
    if budget and budget["mode"] == "saving" and \
            now.astimezone(ZoneInfo("America/New_York")).hour not in APIFY_PRIORITY_SLOTS_ET:
        log.info(f"Apify spend ${budget['used_usd']} ahead of pace ${budget['pace_usd']}: late-night slots only")
        return {**reuse, "skipped": "budget_saving"}
    stored = (hours_store.get("venues") or {})
    names = {v["place_id"]: n for n, v in stored.items() if isinstance(v, dict) and v.get("place_id")
             and v.get("kind") == "pizza" and not v.get("permanently_closed")}
    if not names:
        return {**reuse, "skipped": "no_place_ids"}
    refresh_hours = venue_hours_due(hours_store, now)
    body = {"placeIds": list(names), "scrapePlaceDetailPage": True, "maxReviews": 0, "maxImages": 0,
            "language": "en"}
    usage["runs"] = usage.get("runs", 0) + 1   # counted before the call: a timed-out run may still be billed
    reuse["attempted_at"] = now.isoformat()

    def failed(code):
        return {**reuse, "usage": usage, "error": code, "errors_in_row": int(prev.get("errors_in_row") or 0) + 1,
                "first_error_at": prev.get("first_error_at") or now.isoformat()}
    try:
        async with session.post(f"https://api.apify.com/v2/acts/{APIFY_ACTOR}/run-sync-get-dataset-items?timeout=150",
                                json=body, headers={"Authorization": f"Bearer {token}"},
                                timeout=aiohttp.ClientTimeout(total=180)) as resp:
            if resp.status not in (200, 201):
                detail = (await resp.text())[:200].replace(token, "***")
                log.warning(f"Apify popular times HTTP {resp.status}: {detail}")
                return failed(f"http_{resp.status}")
            items = await resp.json(content_type=None)
    except Exception as e:
        log.warning(f"Apify popular times failed: {type(e).__name__}")
        return failed(type(e).__name__)
    items = [i for i in items if isinstance(i, dict)] if isinstance(items, list) else []
    if not items:
        log.warning(f"Apify popular times: HTTP 200 but no items ({window}, run {usage['runs']} of {month})")
        return failed("empty")
    if refresh_hours:
        try:
            save_hours(apply_apify_hours(hours_store, items, names, now))
            stored = hours_store.get("venues") or {}
            log.info(f"Venue opening hours refreshed from Apify ({len(hours_store.get('errors') or {})} errors)")
        except OSError as e:
            log.warning(f"Venue opening hours not saved: {type(e).__name__}")
    entries = apify_entries(items, names, now, stored)
    if not entries:
        log.warning(f"Apify popular times: {len(items)} items but none matched a stored place ID")
        return failed("unmatched")
    live = sum(e["live"] is not None for e in entries.values())
    log.info(f"Apify popular times ({window}): {len(entries)}/{len(names)} venues, {live} live, run {usage['runs']} of {month}")
    return {"entries": entries, "usage": usage, "fetched_at": now.isoformat(), "attempted_at": now.isoformat(),
            "window": window, "errors_in_row": 0, **({"budget": budget} if budget else {}),
            **({"hours_refreshed": True} if refresh_hours else {})}


PIZZA_SOURCE_STALE = timedelta(hours=26)   # four evening slots a day: a whole day without a good run is a fault


def pizza_source_issue(popular: dict, now: datetime) -> dict | None:
    """Why the live pizza source is not delivering, or None. 'error' needs two failed paid runs in a row
    (one can be a passing hiccup); 'stale' is no good run for PIZZA_SOURCE_STALE; 'monthly_cap' and 'no_token'
    are configuration limits. Shown on the pizza card and sent to the owner by collection_watchdog."""
    popular = popular or {}
    if popular.get("skipped") in ("monthly_cap", "budget_stop", "no_token"):
        return {"kind": popular["skipped"]}
    if popular.get("error") and int(popular.get("errors_in_row") or 0) >= 2:
        return {"kind": "error", "detail": str(popular["error"])[:40], "since": popular.get("first_error_at"),
                "errors_in_row": int(popular["errors_in_row"])}
    try:
        ok = datetime.fromisoformat(str(popular.get("fetched_at")).replace("Z", "+00:00"))
        ok = ok if ok.tzinfo else None
    except ValueError:
        ok = None
    if ok is not None and now - ok >= PIZZA_SOURCE_STALE:
        return {"kind": "stale", "since": ok.isoformat()}
    return None


async def fetch_pizza(session: aiohttp.ClientSession, previous_shops, popular=None, previous_summary=None,
                      previous_log=None) -> dict:
    """
    五角大廈周邊披薩店人流：公開熱門時段資料（fetch_pizza_feed）為主，自有 BestTime 補缺。
    即時值僅在美東 16–24 時、且已由 besttime_setup.py 建檔（有 venue_id）的店查詢，每店每輪 1 credit；
    平常人流取自建檔時存下的每週預測（data/besttime_venues.json），本函式不建檔、不另扣點。
    主要來源給平常人流與 90 分鐘內的即時值（data_source='feed'）；它缺的店才用自有 BestTime 補；
    前台不顯示來源名稱。
    """
    from pizza_traffic import (PIZZA_VENUES, build_shops, confirm_level, load_venues, spike_events, summarize,
                               update_log)
    venues = load_venues()
    key = os.environ.get("BESTTIME_API_KEY", "").strip()
    et_hour = besttime_et_hour()
    queried = bool(key) and et_hour is not None and et_hour in BAR_QUERY_ET_HOURS
    ready = [n for n in PIZZA_VENUES if ((venues.get("venues") or {}).get(n) or {}).get("venue_id")]
    live = {}
    if queried and ready:
        results = await asyncio.gather(*(besttime_live(session, key, PIZZA_VENUES[n]) for n in ready))
        live = dict(zip(ready, results))
    from pizza_traffic import feed_shops
    popular = (await popular) if asyncio.isfuture(popular) or asyncio.iscoroutine(popular) else (popular or {})
    main = {n: e for n, e in (popular.get("entries") or {}).items() if n in PIZZA_VENUES}
    feed = dict(main)
    if any(not (main.get(n) or {}).get("usual_week") for n in PIZZA_VENUES):
        # Public feed only fills shops Apify did not cover (no request when Apify has all six).
        for n, e in feed_shops(await fetch_pizza_feed(session)).items():
            feed.setdefault(n, e)
    now = datetime.now(timezone.utc)
    shops = build_shops(live, venues, previous_shops, now, queried, feed)
    # A block-wide rush needs two rounds in a row (pizza_traffic.confirm_level).
    summary = confirm_level(summarize(shops, venues, queried, now), previous_summary)
    messages = {n: r["error_message"] for n, r in live.items() if r.get("error_message")}
    if messages:
        summary["messages"] = messages
    summary["feed_live"] = sum(s["data_source"] == "feed" for s in shops)
    summary["apify_live"] = sum(s["data_source"] == "apify" for s in shops)
    issue = pizza_source_issue(popular, now)
    if issue:
        summary["source_issue"] = issue
        log.warning(f"Pizza live source issue: {issue}")
    log.info(f"Pizza: state={summary['state']} live={summary['live_count']}/{summary['total']} "
             f"(feed {summary['feed_live']}) ready={len(ready)} feed_shops={len(feed)} "
             f"level={summary['level']} index={summary['index']}")
    return {"shops": shops, "summary": summary, "events": spike_events(shops),
            "log": update_log(previous_log, summary, shops)}


def stored_venue_hours() -> dict | None:
    """Opening hours in data/venue_hours.json (refreshed from Apify about monthly by fetch_popular_times)."""
    from venue_hours import load
    data = load()
    venues = {n: {k: v[k] for k in ("kind", "hours", "permanently_closed") if k in v}
              for n, v in (data.get("venues") or {}).items() if isinstance(v, dict) and isinstance(v.get("hours"), dict)}
    return {"fetched_at": data.get("fetched_at"), "timezone": "America/New_York", "venues": venues} if venues else None


def _bar_reading(bars: list[dict]) -> dict:
    """Shared bar summary: open count and how much quieter than usual the bars are (overtime signal)."""
    live_bars = [b for b in bars if b["live_available"] and b["live_busyness"] is not None]
    result = {"available": bool(live_bars), "bars": bars, "open_count": len(live_bars), "total": len(bars)}
    if live_bars:
        avg_live = sum(b["live_busyness"] for b in live_bars) / len(live_bars)
        deltas = [b["delta"] for b in live_bars if b["delta"] is not None]
        avg_delta = sum(deltas) / len(deltas) if deltas else 0
        # 冷清度：每間酒吧「比平時安靜多少」，正值＝異常冷清＝加班訊號。
        # 先逐間 clamp（熱鬧的店只貢獻 0，不抵銷別家的冷清），再把整體平均與
        # 「最冷清的單店」混合，讓「任一關鍵酒吧變鬼城」也能觸發，同時保留廣度。
        per_empt = [max(0.0, -d) for d in deltas]
        avg_empt = sum(per_empt) / len(per_empt) if per_empt else 0.0
        max_empt = max(per_empt) if per_empt else 0.0
        emptiness = 0.6 * avg_empt + 0.4 * max_empt
        # 加班分數 0–100：冷清度映射（比平時安靜 40% 即封頂），供前端統一分級／重用
        overtime_score = round(min(100.0, emptiness / 40.0 * 100), 1)
        result.update({
            "avg_live_busyness": round(avg_live, 1),
            "avg_delta": round(avg_delta, 1),
            "max_emptiness": round(max_empt, 1),
            "emptiness": round(emptiness, 1),
            "overtime_score": overtime_score,
        })
        log.info(f"Bars: {len(live_bars)}/{len(bars)} open, avg_live={avg_live:.0f}% "
                 f"avg_delta={avg_delta:+.0f}% emptiness={emptiness:.0f} score={overtime_score:.0f}")
    else:
        result["reason"] = "目前無酒吧即時資料；不能推定未營業"
        log.info(f"Bars: no live data ({result.get('reason')})")
    if not live_bars and any(b.get('error') for b in bars):
        result['reason'] = '來源請求或回應失敗；請檢查帳號權限及場地覆蓋'
    return result


def bars_from_popular(entries: dict, now: datetime) -> list[dict]:
    """Apify popular-times entries → the bar rows fetch_bars returns (delta = live − usual this hour, in points)."""
    from pizza_traffic import FEED_MAX_AGE, usual_at
    rows = []
    for bar in PENTAGON_BARS:
        e = entries.get(bar["name"]) or {}
        try:
            fresh = now - datetime.fromisoformat(str(e.get("recorded_at")).replace("Z", "+00:00")) <= FEED_MAX_AGE
        except ValueError:
            fresh = False
        live = e.get("live") if fresh else None
        usual = usual_at(e.get("usual_week"), now)
        rows.append({"name": bar["name"], "live_available": live is not None, "live_busyness": live,
                     "forecasted": usual, "delta": live - usual if live is not None and usual is not None else None,
                     "open": False if e.get("closed") else (True if live is not None else None),
                     "data_source": "apify" if e else "none",
                     **({"live_text": e["live_text"]} if live is not None and e.get("live_text") else {}),
                     **({"no_popular_times": True} if e and not e.get("usual_week") else {})})
    return rows


async def fetch_bars(session: aiohttp.ClientSession, popular=None) -> dict:
    popular = (await popular) if asyncio.isfuture(popular) or asyncio.iscoroutine(popular) else (popular or {})
    entries = {b["name"]: (popular.get("entries") or {}).get(b["name"]) for b in PENTAGON_BARS}
    if any(entries.values()):
        # Google popular times via Apify (one shared run with the pizza shops); BestTime is no longer needed.
        return {**_bar_reading(bars_from_popular({k: v for k, v in entries.items() if v}, datetime.now(timezone.utc))),
                "source": "apify"}
    key = os.environ.get("BESTTIME_API_KEY", "").strip()
    if not key:
        return {"available": False, "reason": "未設定 BESTTIME_API_KEY", "bars": []}

    # 只查已在 BestTime 建檔的酒吧；未建檔的查了只會拿到 409／404，不是來源故障
    from pizza_traffic import load_venues
    stored = load_venues().get("bars") or {}
    ready = [b for b in PENTAGON_BARS if (stored.get(b["name"]) or {}).get("venue_id")]
    if not ready:
        return {"available": False, "setup_needed": True, "reason": "尚未在 BestTime 建檔", "bars": []}

    # 只在美東傍晚下班時段查詢（省 credit）
    et_hour = besttime_et_hour()
    if et_hour is not None and et_hour not in BAR_QUERY_ET_HOURS:
        return {"available": False, "reason": "非下班時段（僅美東 16–24 時查詢）",
                "off_hours": True, "et_hour": et_hour, "bars": []}

    async def one(bar):
        result = await besttime_live(session, key, bar)
        for extra in ("venue_lat", "venue_lng", "venue_address"):
            result.pop(extra, None)
        return result

    bars = await asyncio.gather(*(one(b) for b in ready))
    return _bar_reading(bars)


# ─────────────────────────────────────────────────────────────
# 地區風險引擎 — 「哪些地區快打起來」
# ─────────────────────────────────────────────────────────────
def _region_poly_score(cfg: dict, polymarket: list[dict]) -> tuple[float | None, str | None]:
    """
    該地區相關盤口的交易量加權戰爭機率（0-100）。
    和平方向的盤（停火/協議）反向計分：停火機率低 = 戰爭持續。
    回傳 (score, 最具代表性的盤口問題)
    """
    selected = [m for m in polymarket if any(kw in (m.get("question") or "").lower() for kw in cfg["poly_kw"]) and market_risk(m) is not None]
    top = max(selected, key=lambda m: m.get("volume", 0), default={})
    return market_average(selected), top.get("question")


# Only questions that ask directly whether a war starts: an inverted ceasefire/peace price is not an outbreak
# probability, and a thin market is too easy to move.
WAR_ODDS_ASK = re.compile(r"\b(invad\w*|invasion|blockad\w*|military clash|clash|war with|declare war|go to war)\b", re.I)
WAR_ODDS_MIN_VOLUME = 100_000


def region_war_odds(cfg: dict, polymarket: list[dict]) -> dict | None:
    """The highest market-implied chance (0-100) that a war or military clash starts in this region,
    from live, liquid markets that ask exactly that. None when no market qualifies."""
    best = None
    for m in polymarket or []:
        q = m.get("question") or ""
        if not any(kw in q.lower() for kw in cfg["poly_kw"]) or PEACE.search(q) or not WAR_ODDS_ASK.search(q):
            continue
        risk, volume = market_risk(m), m.get("volume")
        if risk is None or not number(volume) or volume < WAR_ODDS_MIN_VOLUME:
            continue
        if best is None or risk > best["prob"]:
            best = {"prob": round(risk, 1), "question": q, "question_zh": m.get("question_zh"),
                    "end_date": m.get("end_date"), "volume": round(volume), "slug": m.get("slug")}
    return best


# Headlines naming force or military action explain a score jump better than diplomacy or sanctions news.
HEADLINE_ACTION = re.compile(r"導彈|飛彈|彈道|發射|空襲|襲擊|攻擊|打擊|轟炸|砲擊|炮擊|開火|交火|入侵|擊落|無人機|演習|圍台|封鎖|"
                             r"missile|launch|strike|attack|airstrike|shell|drone|invasion|drill|blockade|fire[sd]? ", re.I)


_HEADLINE_TAIL = re.compile(r"^(?P<head>.+?)\s*(?:[｜|]|[-–—])\s*(?P<tail>[^｜|\-–—]{1,14})$")
_HEADLINE_TAGS = re.compile(r"^(?:#.+|.*(?:新聞|電台|電臺|電視|日報|時報|晚報|週刊|網)|國際|兩岸|政治|軍事|焦點|鏡轉全球|即時)$")


def clean_headline(title, source=None):
    """Drop trailing source/section tags left by RSS feeds and translation
    (「…有效」-新聞-台灣國際電台, …｜鏡轉全球｜#鏡新聞, …外海- 國際). A tail is removed only when it is
    the item's source or looks like a section or outlet tag, so real wording after a dash stays."""
    if not isinstance(title, str):
        return title
    t = title.strip()
    for _ in range(4):
        m = _HEADLINE_TAIL.match(t)
        tail = m.group("tail").strip() if m else ""
        if not m or not (tail == (source or "").strip() or _HEADLINE_TAGS.match(tail)):
            break
        t = m.group("head").rstrip(" -–—｜|")
    return t or title


# Opinion pieces and bare topic labels say nothing about what happened.
HEADLINE_SKIP = re.compile(r"^\s*(?:opinion|editorial|analysis|commentary|letters?|op-ed)\b|社論|評論|觀點|投書|致編輯信|讀者來函", re.I)


def headline_usable(item) -> bool:
    title = (item.get("title_zh") or item.get("title") or "").strip()
    return len(title) >= 6 and not any(HEADLINE_SKIP.search(str(item.get(k) or "")) for k in ("title", "title_zh"))


def attach_region_headlines(regions: list[dict], news: list[dict]) -> None:
    """One fresh headline per region (already sampled per region by the news collector), so a card can say
    why its score moved. Skips opinion pieces and bare labels; then Chinese titles, military-action
    headlines, newest. Context only; it is not scored."""
    for r in regions:
        items = [n for n in news or [] if isinstance(n, dict) and n.get("region") == r["key"] and not n.get("stale")
                 and headline_usable(n) and str(n.get("url", "")).startswith(("https://", "http://"))]
        action = lambda n: bool(HEADLINE_ACTION.search(" ".join(str(n.get(k) or "") for k in ("title_zh", "title", "title_en"))))
        items.sort(key=lambda n: (bool(n.get("title_zh")), action(n), str(n.get("ts") or "")), reverse=True)
        if items:
            n = items[0]
            r["headline"] = {"title": n.get("title_zh") or n.get("title"), "url": n["url"],
                             "ts": n.get("ts"), "source": n.get("domain")}


def region_level(score):
    if score is None: return "INSUFFICIENT_DATA"
    if score >= 65: return "CRITICAL"
    if score >= 45: return "HIGH"
    if score >= 25: return "ELEVATED"
    return "WATCH"


DISPLAY_WINDOW_HOURS = 6.5
REGION_LEVELS = ("WATCH", "ELEVATED", "HIGH", "CRITICAL")
REGION_THRESHOLDS = (25, 45, 65)
LEVEL_BUFFER = 3   # points past a threshold before the shown level changes (backtest 11/4–12/5: Taiwan 76 → 38 changes)


def sticky_region_level(score, previous_level):
    """Shown level with a buffer: moving up a level needs threshold + LEVEL_BUFFER, moving down needs
    threshold − LEVEL_BUFFER, so a score hovering on a line (Taiwan sat within 3 points of 25 half of the
    month) does not flip the label, colour and banner every run. The score itself is unchanged."""
    plain = region_level(score)
    if score is None or previous_level not in REGION_LEVELS:
        return plain
    i = REGION_LEVELS.index(previous_level)
    while i < 3 and score >= REGION_THRESHOLDS[i] + LEVEL_BUFFER:
        i += 1
    while i > 0 and score < REGION_THRESHOLDS[i - 1] - LEVEL_BUFFER:
        i -= 1
    return REGION_LEVELS[i]


def region_display(regions: list[dict], history: list[dict], now: datetime,
                   previous_levels: dict | None = None) -> None:
    """
    Shown region score = median of this run and the two previous runs (about 6 hours).
    News intensity only looks at a 2-hour window, so one headline moves a score 15-20 points and back.
    A median ignores a single-run spike or drop but follows a change that holds for two runs, without
    shrinking it the way an average would. The run's own score stays in score_raw/level_raw (history,
    owner alerts). Shown = raw when the airspace confirms (closure or NOTAM ≥ 75), when fewer than two
    earlier scores exist within 6.5 h, or when this run has no score.
    The shown level then follows sticky_region_level against the previous snapshot's level, except when the
    airspace confirms (immediate).
    """
    previous_levels = previous_levels or {}
    cutoff = now - timedelta(hours=DISPLAY_WINDOW_HOURS)
    for r in regions:
        raw = r.get("score")
        r["score_raw"], r["level_raw"] = raw, r.get("level")
        earlier = []
        for h in reversed(history or []):
            try:
                ts = datetime.fromisoformat(str(h.get("ts")).replace("Z", "+00:00"))
            except (TypeError, ValueError, AttributeError):
                continue
            v = (h.get("regions") or {}).get(r["key"])
            if h.get("model_version") == MODEL_VERSION and cutoff <= ts < now and number(v):
                earlier.append(v)
            if len(earlier) == 2:
                break
        f = r.get("factors") or {}
        if raw is None:
            r["display"] = {"method": "latest"}
            continue
        if f.get("notam_closure") is True or (number(f.get("notam")) and f["notam"] >= 75):
            r["display"] = {"method": "airspace"}
            continue
        if len(earlier) < 2:
            r["display"] = {"method": "latest"}
        else:
            shown = sorted([raw, *earlier])[1]
            r["score"] = shown
            r["display"] = {"method": "median3", "samples": [earlier[1], earlier[0], raw]}
        level = sticky_region_level(r["score"], previous_levels.get(r["key"]))
        if level != region_level(r["score"]):
            r["display"]["level_held"] = True
        r["level"] = level


def no_market_excess(relative_score: float) -> float:
    """A relative score (50 = the region's usual level) → how far above usual, 0–100."""
    return max(0.0, min(100.0, (relative_score - 50.0) * 2))


def build_region_risks(polymarket: list[dict], gdelt: dict,
                       firms: dict, aviation: dict,
                       notams: dict | None = None, gdelt_events: dict | None = None) -> list[dict]:
    notams = notams or {}
    event_regions = (gdelt_events or {}).get("regions") or {}
    by_region_hits = firms.get("conflict_counts")
    avi_by_region = aviation.get("region_counts")

    regions_out = []
    for key, cfg in REGIONS.items():
        factors = {}
        weights = {}

        poly_score, top_q = _region_poly_score(cfg, polymarket)
        if poly_score is not None:
            factors["poly"] = round(poly_score, 1)
            weights["poly"] = 0.35

        g = gdelt.get(key)
        if g and not g.get("stale"):
            # 新聞量佔全球 % → 0-100（1% ≈ 25 分；重大戰事平時 2-3%，激增 4%+ 滿分）
            factors["gdelt"] = round(min(100.0, g["latest"] * 25), 1)
            factors["gdelt_delta"] = g["delta_pct"]
            weights["gdelt"] = 0.25
        else:
            ev = event_regions.get(key) or {}
            if not ev.get("stale") and number(ev.get("score")):
                # 事件檔備援：相對自身 48h 基準（基準=50），與 DOC 百分比不同定義。
                factors["gdelt"] = ev["score"]
                factors["gdelt_delta"] = ev.get("delta_pct")
                factors["gdelt_source"] = "events"
                weights["gdelt"] = 0.25

        nt = notams.get(key)
        rel = (nt or {}).get("relative") or {}
        if nt and not nt.get("stale"):
            factors["notam_danger"] = nt["danger"]
            factors["notam_closure"] = nt["closure"]
            # Scored only against the region's own 7-day level; no score while that baseline is short.
            if number(rel.get("score")):
                factors["notam"] = rel["score"]
                factors["notam_baseline"] = rel.get("baseline_danger")
                factors["notam_source"] = "relative"
                weights["notam"] = 0.15

        # Thermal detections are shown as observations, not scored as confirmed warfare.
        if by_region_hits is not None and not firms.get("stale") and not firms.get("error"):
            factors["firms_hotspots"] = sum(by_region_hits.get(r, 0) for r in cfg["firms"])
        # Broad ADS-B areas overlap (Taiwan/Korea/South China Sea). Counts are context only.
        if avi_by_region is not None and not aviation.get("error"):
            factors["avi_count"] = sum(avi_by_region.get(r, 0) for r in cfg["avi_regions"])
        if poly_score is None and top_q is None:
            # No prediction market exists for this region at all (e.g. North Korea), so the 60% bar
            # could never be met. Score it from news + airspace only, both required, and say so.
            factors["no_market"] = True
            # Both relative scores read 50 at the region's usual level, which alone would sit above the
            # HIGH line (45). Without a market to anchor them, score only the excess over usual:
            # usual or quieter = 0, twice the usual score (the 100 cap) = 100.
            excess = {k: no_market_excess(factors[k]) for k in ("gdelt", "notam")
                      if number(factors.get(k)) and (k == "notam" or factors.get("gdelt_source") == "events")}
            if "gdelt" in factors and "gdelt" not in excess and number(factors["gdelt"]):
                excess["gdelt"] = factors["gdelt"]  # DOC share of coverage is absolute, not relative to usual
            factors["no_market_scored"] = {k: round(v, 1) for k, v in excess.items()}
            score, coverage = aggregate(excess, {"gdelt": .25, "notam": .15}, min_coverage=.40, min_factors=2)
        else:
            score, coverage = aggregate(factors, {"poly": .35, "gdelt": .25, "notam": .15, "firms": .12, "avi": .13}, min_coverage=.60, min_factors=2)

        level = region_level(score)

        regions_out.append({
            "key": key, "name": cfg["name"], "flag": cfg["flag"],
            "score": score, "level": level, "coverage": coverage, "model_version": MODEL_VERSION,
            "factors": factors, "top_market": top_q,
            "war_odds": region_war_odds(cfg, polymarket),
        })

    regions_out.sort(key=lambda r: -(r["score"] if r["score"] is not None else -1))
    return regions_out


# ─────────────────────────────────────────────────────────────
# 歷史趨勢 — 供前端顯示「風險上升中/下降中」（提前預警的關鍵）
# ─────────────────────────────────────────────────────────────
def update_history(score: dict, pizza_index, regions: list[dict], wiki_score=None,
                   aviation: dict | None = None) -> list[dict]:
    from datetime import timedelta
    history = []
    try:
        history = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
        if not isinstance(history, list):
            history = []
    except Exception:
        pass

    now = datetime.now(timezone.utc)
    rec = {
        "ts": now.isoformat(timespec="minutes"),
        "model_version": MODEL_VERSION,
        "combined": score["combined_score"],
        "poly": score["polymarket_score"],
        "pizza": pizza_index,
        "wiki": wiki_score,
        "regions": {r["key"]: r.get("score_raw", r["score"]) for r in regions},
        "regions_shown": {r["key"]: r["score"] for r in regions},
        # Preserve the exact contributing factor set; absent metadata stays unknown.
        "score_basis": {
            # Events-file news intensity is a different measurement: keep it a distinct basis key.
            "combined": sorted(("g_events" if k == "g" and score.get("g_source") == "events" else k)
                               for k in WEIGHTS if number((score.get("factors") or {}).get(k))),
            "regions": {r["key"]: sorted(("gdelt_events" if k == "gdelt" and (r.get("factors") or {}).get("gdelt_source") == "events"
                                          else "notam_rel" if k == "notam" and (r.get("factors") or {}).get("notam_source") == "relative" else k)
                        for k in ("poly", "gdelt", "notam")
                        if number((r.get("factors") or {}).get(k))) for r in regions},
        },
    }
    # 記錄軍機各機型架數（供 AVI 卡片 24h/7d/30d 歷史變化；短鍵省空間）
    s = {} if (aviation or {}).get("error") else ((aviation or {}).get("summary") or {})
    rec["avi"] = None if (aviation or {}).get("error") else {"t": s.get("tankers", 0), "a": s.get("awacs", 0),
                  "u": s.get("uav", 0), "c": s.get("c4isr", 0), "tot": s.get("total", 0)}
    history.append(rec)
    # 保留 31 天（30 天變化需要）
    cutoff = (now - timedelta(days=31)).isoformat()
    history = [h for h in history if h.get("ts", "") >= cutoff]
    HISTORY_FILE.write_text(json.dumps(history, ensure_ascii=False), encoding="utf-8")
    return history


# ─────────────────────────────────────────────────────────────
# 💰 經濟避險指標（伺服器端抓 Yahoo，供長期封存；前端另有即時版本）
#   與前端 FIN 卡片相同標的：金/布油/瑞郎/VIX/小麥 + 四檔國防股
# ─────────────────────────────────────────────────────────────
FIN_TICKERS = ["GC=F", "BZ=F", "USDCHF=X", "^VIX", "ZW=F", "LMT", "RTX", "NOC", "GD",
               "^TNX", "^FVX", "^TYX"]   # 美 10/5/30 年公債殖利率（資金逃向安全資產）

# FRED 免費 API（信用利差代理；需設定 FRED_API_KEY 環境變數才啟用）
FRED_API_KEY = os.environ.get("FRED_API_KEY", "")
FRED_SERIES = {"em_oas": "BAMLEMCBPIOAS",   # ICE BofA 新興市場公司債利差（廣義 EM 風險）
               "hy_oas": "BAMLH0A0HYM2"}    # ICE BofA 美國高收益債利差（信用壓力）

async def fetch_fred(session: aiohttp.ClientSession) -> dict:
    """抓 FRED 信用利差（最新一筆）。未設定 FRED_API_KEY 時回傳空 dict（優雅略過）。"""
    if not FRED_API_KEY:
        return {}
    from fred_quality import parse_observation
    out = {"observations": {}}
    for name, sid in FRED_SERIES.items():
        params = {"series_id": sid, "api_key": FRED_API_KEY,
                  "file_type": "json", "sort_order": "desc", "limit": 1}
        try:
            async with session.get("https://api.stlouisfed.org/fred/series/observations",
                                   params=params, timeout=aiohttp.ClientTimeout(total=15)) as resp:
                resp.raise_for_status()
                j = await resp.json(content_type=None)
            observation = parse_observation(j)
            out[name] = observation["value"]
            out["observations"][name] = {**observation, "series_id": sid}
        except Exception as e:
            out[name] = None
            out["observations"][name] = {"series_id": sid, "status": "unavailable"}
            log.warning("FRED %s fetch failed: %s", sid, type(e).__name__)
    log.info("FRED: fetched %s/%s series", sum(out.get(k) is not None for k in FRED_SERIES), len(FRED_SERIES))
    return out

async def fetch_finance(session: aiohttp.ClientSession) -> dict:
    import urllib.parse
    out = {}
    for sym in FIN_TICKERS:
        url = ("https://query1.finance.yahoo.com/v8/finance/chart/"
               + urllib.parse.quote(sym) + "?interval=1d&range=3mo")
        for attempt, backoff in ((1, 2), (2, 0)):
            try:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=15),
                        headers={"User-Agent": "Mozilla/5.0 (compatible; warhub/1.0)"}) as resp:
                    j = await resp.json(content_type=None)
                r = (((j or {}).get("chart") or {}).get("result") or [None])[0]
                if not r:
                    raise ValueError("no result")
                meta = r.get("meta") or {}
                price = meta.get("regularMarketPrice")
                closes = [c for c in ((((r.get("indicators") or {}).get("quote") or [{}])[0]).get("close") or [])
                          if c is not None]
                prev = closes[-2] if len(closes) >= 2 else meta.get("chartPreviousClose")
                chg = round((price - prev) / prev * 100, 2) if (price and prev) else None
                base = closes[-31:-1]
                ma30 = round(sum(base) / 30, 4) if len(base) == 30 else None
                dev = round((price - ma30) / ma30 * 100, 1) if (price and ma30) else None
                out[sym] = {"price": price, "chg": chg, "ma30": ma30, "dev": dev, "observed_at": datetime.fromtimestamp(meta["regularMarketTime"], timezone.utc).isoformat() if meta.get("regularMarketTime") else None}
                break
            except Exception as e:
                if backoff:
                    await asyncio.sleep(backoff)
                else:
                    log.warning(f"finance {sym} fetch failed: {e}")
        await asyncio.sleep(0.3)
    log.info(f"FINANCE: fetched {len(out)}/{len(FIN_TICKERS)} tickers")
    return out


def update_daily_metrics(score: dict, pizza_index, pizza_level, firms: dict,
                         aviation: dict | None, wiki_score, nuclear_seismic: dict | None,
                         regions: list[dict], finance: dict | None = None,
                         fred: dict | None = None) -> None:
    """把所有伺服器端指標每日封存一筆到 metrics_daily.json（台北日期為 key、
    當日最後一次執行覆蓋、保留 ~2 年）。供未來繪製各指標長期趨勢圖。
    含經濟避險指標（金/油/瑞郎/VIX/小麥＋國防股，伺服器端抓 Yahoo）；
    末日時鐘為靜態值故不封存。"""
    from datetime import timedelta
    store = {}
    try:
        store = json.loads(METRICS_DAILY_FILE.read_text(encoding="utf-8")).get("days") or {}
    except Exception:
        store = {}
    # 防呆：若歷史檔一時讀不到，至少沿用上一份 data.json 內嵌的封存
    if not store:
        try:
            store = (json.loads(DATA_FILE.read_text(encoding="utf-8"))
                     .get("metrics_daily") or {}).get("days") or {}
        except Exception:
            store = {}

    recorded_at = datetime.now(timezone.utc)
    tp = (recorded_at + timedelta(hours=8)).date().isoformat()
    s = {} if (aviation or {}).get("error") else ((aviation or {}).get("summary") or {})
    rec = {
        "recorded_at": recorded_at.isoformat(),
        "model_version": MODEL_VERSION,
        "combined": score.get("combined_score"),
        "poly":     score.get("polymarket_score"),
        "level":    score.get("alert_level"),
        "pizza":    pizza_index,
        "pizza_level": pizza_level,
        "wiki":     wiki_score,
        "firms":    (firms or {}).get("total_24h"),
        "avi_total": s.get("total"),
        "avi_tank":  s.get("tankers"),
        "avi_awacs": s.get("awacs"),
        "avi_uav":   s.get("uav"),
        "avi_c4isr": s.get("c4isr"),
        "seismic":  (nuclear_seismic or {}).get("total_72h"),
        "regions":  {r["key"]: r.get("score_raw", r.get("score")) for r in (regions or [])},
    }
    # 經濟避險指標（僅存價格，供長期趨勢；油價戰爭溢價＝布油現價−30日均）
    f = finance or {}
    def _px(sym): return (f.get(sym) or {}).get("price")
    oil = _px("BZ=F"); oil_ma = (f.get("BZ=F") or {}).get("ma30")
    fin_rec = {
        "gold":   _px("GC=F"),
        "oil":    oil,
        "usdchf": _px("USDCHF=X"),
        "vix":    _px("^VIX"),
        "wheat":  _px("ZW=F"),
        "oil_premium": (round(oil - oil_ma, 2) if (oil and oil_ma) else None),
        "lmt": _px("LMT"), "rtx": _px("RTX"), "noc": _px("NOC"), "gd": _px("GD"),
        "ust10": _px("^TNX"), "ust5": _px("^FVX"), "ust30": _px("^TYX"),
    }
    # 信用利差（FRED；未設 key 時為 None）
    fr = fred or {}
    fin_rec["em_oas"] = fr.get("em_oas")
    fin_rec["hy_oas"] = fr.get("hy_oas")
    fin_rec["fred_observation_dates"] = {k: v.get("observation_date") for k, v in (fr.get("observations") or {}).items()}
    # Only a complete six-signal observation supports a comparable 0–6 count.
    fin_rec.update(risk_off_cluster(f))
    rec["fin"] = fin_rec
    store[tp] = rec  # 當日最後一次執行覆蓋
    # 保留約 2 年
    cutoff = (datetime.now(timezone.utc) + timedelta(hours=8) - timedelta(days=730)).date().isoformat()
    store = {d: v for d, v in store.items() if d >= cutoff}
    try:
        METRICS_DAILY_FILE.write_text(json.dumps({"days": store}, ensure_ascii=False), encoding="utf-8")
    except Exception as e:
        log.warning(f"metrics_daily write error: {e}")
    return store


def compute_avi_trends(history: list[dict]) -> dict | None:
    """
    由 history 計算軍機三機型（加油機/預警機/偵察無人機）相對過去 24h/7d/30d
    平均的變化%。資料不足時回傳 None（前端顯示「累積中」）。
    """
    from datetime import timedelta
    pts = []
    for h in history:
        avi = h.get("avi")
        if not avi:
            continue
        try:
            pts.append((datetime.fromisoformat(h["ts"]), avi))
        except Exception:
            continue
    if not pts:
        return None
    now, cur = pts[-1][0], pts[-1][1]
    past = pts[:-1]  # 排除當前點

    def pct(days, key, min_pts):
        cutoff = now - timedelta(days=days)
        vals = [a.get(key, 0) for (t, a) in past if t >= cutoff]
        if len(vals) < min_pts:
            return None
        avg = sum(vals) / len(vals)
        if avg <= 0:
            return None
        return round((cur.get(key, 0) - avg) / avg * 100)

    out = {}
    for name, key in (("tankers", "t"), ("awacs", "a"), ("uav", "u"), ("c4isr", "c")):
        out[name] = {
            "d1":  pct(1,  key, 3),    # 24h：至少 3 點
            "d7":  pct(7,  key, 12),   # 7天：至少 12 點
            "d30": pct(30, key, 24),   # 30天：至少 24 點
        }
    return out


# ─────────────────────────────────────────────────────────────
# Combined score
# ─────────────────────────────────────────────────────────────
def aviation_baseline(history, now, window_hours=2):
    """
    Same-time-of-day 7-day baseline for visible military aircraft.
    Counts swing ~4x between US night and US afternoon, so an all-hours average turns every
    afternoon into a false surge. Only readings within ±window_hours of the current UTC hour
    are compared; needs ≥5 such readings spread over ≥5 days, else None (unscored, not zero).
    """
    from datetime import timedelta
    pts = []
    for h in history or []:
        try:
            t = datetime.fromisoformat(h["ts"])
            tot = (h.get("avi") or {}).get("tot")
        except (KeyError, TypeError, ValueError):
            continue
        if not isinstance(tot, (int, float)) or isinstance(tot, bool) or tot <= 0 or not (now - timedelta(days=7) <= t < now):
            continue
        minutes = abs((t.hour * 60 + t.minute) - (now.hour * 60 + now.minute))
        if min(minutes, 1440 - minutes) <= window_hours * 60:
            pts.append((t, tot))
    if len(pts) < 5 or len({t.date() for t, _ in pts}) < 5:
        return None
    return {"avg": round(sum(v for _, v in pts) / len(pts), 1), "samples": len(pts)}


def calculate_score(pizza_index, polymarket, **sources):
    return calculate_wpi(pizza_index, polymarket, **sources)


async def fetch_kalshi(session, previous=None):
    """Three reviewed background series; no scoring, trading or notifications."""
    from kalshi_client import refresh
    from kalshi_market_data import BACKGROUND_SERIES
    previous = previous if isinstance(previous, dict) else {}
    # Seed exact translations only; never promote bootstrap quotes to a new time.
    seed = {}
    if not previous.get('markets'):
        try:
            seed = json.loads((Path(__file__).resolve().parents[1] / 'research' / 'kalshi-initial.json').read_text(encoding='utf-8'))
        except (OSError, ValueError):
            pass
    result = await refresh(session, list(BACKGROUND_SERIES), previous,
                           authorized=True, include_background=True)
    if result.get('reused') or not result.get('markets'):
        return result
    cached = {m.get('question'): m['question_zh'] for m in (previous.get('markets') or seed.get('markets') or [])
              if isinstance(m, dict) and m.get('question') and m.get('question_zh')}
    # Only translate the bounded display set. Full selected records are preserved.
    result['markets'].sort(key=lambda m: -(m.get('volume_24h_contracts') or 0))
    try:
        await _translate_market_questions(session, result['markets'][:12], cached=cached)
    except Exception:
        log.warning('Kalshi title translation unavailable; preserve original quotes')
    return result


async def pizza_quick_update() -> bool:
    """Hourly pizza-only update between the two-hourly full collections (WARHUB_COLLECTION_MODE=pizza).

    Runs only fetch_popular_times (which decides whether a paid Apify run is due) and, when it ran, rebuilds the
    pizza shops, bars and pizza summary in the saved snapshot and checks the owner-only pizza surge alert.
    Everything else in data.json, including updated_at, the WPI and history, stays as the last full run left it.
    Returns True when data.json was rewritten (the workflow commits only then).
    """
    try:
        previous = json.loads(DATA_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        log.warning("pizza quick update: no saved snapshot; skipped")
        return False
    if not isinstance(previous, dict) or not previous.get("updated_at"):
        return False
    async with aiohttp.ClientSession() as session:
        popular = await fetch_popular_times(session, previous)
        before = previous.get("popular_times") or {}
        if popular.get("skipped") or (popular.get("fetched_at") == before.get("fetched_at")
                                      and popular.get("attempted_at") == before.get("attempted_at")):
            log.info(f"pizza quick update: no new Apify run ({popular.get('skipped')})")
            return False
        if popular.get("error"):
            # Save the failed attempt (error count, usage) so the fault is visible and the budget stays honest.
            log.warning(f"pizza quick update: Apify run failed ({popular['error']}, {popular.get('errors_in_row')} in a row)")
        pizza = await fetch_pizza(session, previous.get("pizza"), popular, previous.get("pizza_summary"),
                                  previous.get("pizza_log"))
        bars = await fetch_bars(session, popular)
    now = datetime.now(timezone.utc)
    output = dict(previous)
    output.update({
        "pizza": pizza["shops"], "pizza_summary": pizza["summary"], "pizza_index": pizza["summary"]["index"],
        "pizza_events": pizza["events"], "pizza_log": pizza.get("log", previous.get("pizza_log")), "bars": bars, "popular_times": popular,
        "venue_hours": stored_venue_hours(), "pizza_updated_at": now.isoformat(),
    })
    if os.environ.get("WARHUB_NO_NOTIFY", "0").strip().lower() not in ("1", "true", "yes", "on"):
        try:
            from alerts import run_pizza_notification
            output["_notify"] = await run_pizza_notification(output, previous.get("_notify") or {})
        except Exception as e:
            log.warning(f"pizza notify skipped: {type(e).__name__}")
    DATA_FILE.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")
    log.info(f"pizza quick update: level={pizza['summary']['level']}, live={pizza['summary']['live_count']}, "
             f"window={popular.get('window')}")
    return True


async def main():
    import time
    if os.environ.get("WARHUB_COLLECTION_MODE") == "pizza":
        await pizza_quick_update()
        return
    from collection_policy import plan
    try:
        previous = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        if not isinstance(previous, dict): previous = {}
    except (OSError, ValueError):
        previous = {}
    collection = plan(previous, os.environ.get("WARHUB_COLLECTION_MODE", "full"))
    async def measured(name, call):
        started = time.monotonic()
        try:
            return await call
        finally:
            collection["duration_seconds"][name] = round(time.monotonic() - started, 3)
    async with aiohttp.ClientSession() as session:
        trade_api = setup_comtrade(session, previous.get("trade_api"))
        trade_catalog = setup_trade_availability(session, previous.get("trade_availability"))
        popular_task  = asyncio.create_task(measured("popular_times", fetch_popular_times(session, previous)))
        pizza_task    = asyncio.create_task(measured("pizza", fetch_pizza(session, previous.get("pizza"), popular_task,
                                                                  previous.get("pizza_summary"),
                                                                  previous.get("pizza_log"))))
        poly_task     = asyncio.create_task(measured("polymarket", fetch_polymarket(session)))
        aviation_task = asyncio.create_task(measured("aviation", fetch_aviation(session)))
        firms_task    = asyncio.create_task(measured("firms", fetch_firms(session)))
        eonet_task    = asyncio.create_task(measured("eonet", fetch_eonet(session)))
        gdelt_task    = asyncio.create_task(measured("gdelt", fetch_gdelt(session)))
        gdelt_events_task = asyncio.create_task(measured("gdelt_events", fetch_gdelt_events(session, previous.get("gdelt_events"))))
        news_task     = asyncio.create_task(measured("gnews", fetch_gnews(session)))
        food_task     = asyncio.create_task(measured("food_imports", fetch_food_imports(session))) if collection["slow_refresh"] else None
        usda_task     = asyncio.create_task(measured("usda_esr", fetch_usda_esr(session))) if collection["slow_refresh"] else None
        seismic_task  = asyncio.create_task(measured("nuclear_seismic", fetch_nuclear_seismic(session)))
        wiki_task     = asyncio.create_task(measured("wikipedia_anxiety", fetch_wikipedia_anxiety(session)))
        notam_task    = asyncio.create_task(measured("notams", fetch_notams(session)))
        bars_task     = asyncio.create_task(measured("bars", fetch_bars(session, popular_task)))
        (pizza, polymarket, aviation, firms, eonet,
         gdelt, news, nuclear_seismic, wikipedia, notams, bars) = await asyncio.gather(
            pizza_task, poly_task, aviation_task, firms_task, eonet_task,
            gdelt_task, news_task, seismic_task, wiki_task, notam_task, bars_task
        )
        gdelt_events = await gdelt_events_task
        popular_times = await popular_task
        await measured("market_history", fetch_market_history(session, polymarket))
        kalshi = await measured("kalshi", fetch_kalshi(session, previous.get("kalshi")))
        news_sampling = news["sampling"]
        news = news["headlines"]
        food = await food_task if food_task else previous.get("food")
        usda = await usda_task if usda_task else previous.get("usda")
        try:
            food_hist = await measured("food_history", fetch_food_history(session)) if collection["history_refresh"] else previous.get("food_hist")
        except Exception as e:
            log.warning(f"food history skipped: {e}")
            food_hist = []
        try:
            strat = await measured("strategic_imports", fetch_strategic_imports(session)) if collection["slow_refresh"] else previous.get("strat")
        except Exception as e:
            log.warning(f"strategic imports skipped: {e}")
            strat = {}
        try:
            strat_hist = await measured("strategic_history", fetch_strategic_history(session)) if collection["history_refresh"] else previous.get("strat_hist")
        except Exception as e:
            log.warning(f"strategic history skipped: {e}")
            strat_hist = []
        try:
            tw_news = await measured("tw_military_news", fetch_tw_military_news(session))
        except Exception as e:
            log.warning(f"tw military news skipped: {e}")
            tw_news = []
        try:
            pla = await measured("pla_sorties", fetch_pla_sorties(session))
        except Exception as e:
            log.warning(f"pla history skipped: {e}")
            pla = {}
        try:
            finance = await measured("finance", fetch_finance(session))
        except Exception as e:
            log.warning(f"finance skipped: {e}")
            finance = {}
        try:
            fred = await measured("fred", fetch_fred(session)) if collection["slow_refresh"] else previous.get("fred")
        except Exception as e:
            log.warning(f"fred skipped: {e}")
            fred = {}

        english_cache = await english_titles(session, [*news, *tw_news], previous)

    pizza_shops  = pizza["shops"]
    pizza_index  = pizza["summary"]["index"]
    pizza_level  = pizza["summary"]["level"]
    try:
        baseline = aviation_baseline(json.loads(HISTORY_FILE.read_text()), datetime.now(timezone.utc))
        if not aviation.get("error") and baseline:
            aviation["summary"]["anomaly_pct"] = round((aviation["summary"]["total"] / baseline["avg"] - 1)*100,1)
            aviation["summary"]["baseline_7d"] = baseline["avg"]
            aviation["summary"]["baseline_samples"] = baseline["samples"]
    except (ValueError, KeyError, TypeError, OSError):
        pass
    # FIRMS conflict-area counts relative to each region's own 7-day level (fresh snapshots only).
    from firms_baseline import update as firms_update, relative as firms_relative, seed_from_archives as firms_seed
    firms_now = datetime.now(timezone.utc)
    firms_series = previous.get("firms_baseline")
    if not isinstance(firms_series, list) or not firms_series:
        try:
            firms_series = firms_seed(DATA_DIR.parent / "archives", firms_now)
        except OSError:
            firms_series = []
    firms_baseline = firms_update(firms_series, firms, firms_now)
    if isinstance(firms, dict) and not firms.get("error"):
        firms["relative"] = {key: firms_relative(firms_baseline, firms, cfg["firms"])
                             for key, cfg in REGIONS.items() if cfg["firms"]}
    score        = calculate_score(pizza_index, polymarket, aviation=aviation, firms=firms, gdelt=gdelt, wikipedia=wikipedia, finance=finance, gdelt_events=gdelt_events)

    # 前一份 data.json 的警戒等級 + 推播狀態（供 alerts.py 判斷升級/去重）
    prev_level = "NORMAL"
    prev_notify = {}
    try:
        _prev = json.loads(DATA_FILE.read_text(encoding="utf-8"))
        prev_level = _prev["score"]["alert_level"] if _prev["score"].get("model_version") == MODEL_VERSION else "INSUFFICIENT_DATA"
        prev_notify = _prev.get("_notify") or {}
    except Exception:
        pass

    # FIRMS 抓取失敗時沿用上一輪（全球 24h 火點數不可能真的為 0）
    if not firms.get("total_24h"):
        try:
            prev_firms = json.loads(DATA_FILE.read_text(encoding="utf-8")).get("firms") or {}
            if prev_firms.get("total_24h"):
                firms = {**prev_firms, "stale": True}
                log.warning("FIRMS unavailable, carried over previous data")
        except Exception:
            pass

    # NOTAM relative to each region's own 7-day level (the absolute keyword count saturated at 100).
    from notam_baseline import update as notam_update, relative as notam_relative, seed_from_archives
    baseline_now = datetime.now(timezone.utc)
    notam_series = previous.get("notam_baseline")
    if not isinstance(notam_series, dict) or not notam_series:
        try:
            notam_series = seed_from_archives(DATA_DIR.parent / "archives", baseline_now)
        except OSError:
            notam_series = {}
    notam_baseline = notam_update(notam_series, notams, baseline_now)
    for key, record in (notams or {}).items():
        if isinstance(record, dict):
            record["relative"] = notam_relative(notam_baseline.get(key), record)
    for item in [*news, *tw_news]:
        if isinstance(item, dict):
            for k in ("title", "title_zh"):
                if item.get(k):
                    item[k] = clean_headline(item[k], item.get("domain"))
    regions = build_region_risks(polymarket, gdelt, firms, aviation, notams, gdelt_events)
    attach_region_headlines(regions, news)
    try:
        _history_before = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        _history_before = []
    region_display(regions, _history_before if isinstance(_history_before, list) else [], datetime.now(timezone.utc),
                   {r.get("key"): r.get("level") for r in (previous.get("regions") or []) if isinstance(r, dict)})
    history = update_history(score, pizza_index, regions,
                             (wikipedia or {}).get("score"), aviation)
    # 軍機機型 24h/7d/30d 歷史變化（資料累積後自動填入）
    if isinstance(aviation, dict):
        aviation["trends"] = compute_avi_trends(history)
    # 全指標每日長期封存（每日一筆、保留 ~2 年）
    metrics_daily = update_daily_metrics(
        score, pizza_index, pizza_level, firms, aviation,
        (wikipedia or {}).get("score"), nuclear_seismic, regions, finance, fred)

    # Owner reminders only (alerts.py): countries to consider adding, regions to consider retiring. Never scored.
    from region_watch import update as region_watch_update
    region_watch = region_watch_update(previous.get("region_watch"), polymarket, REGIONS, history, datetime.now(timezone.utc))

    output = {
        "updated_at":    datetime.now(timezone.utc).isoformat(),
        "collection":    collection,
        "trade_availability": trade_catalog.cache,
        "trade_api": trade_api.report(),
        # Preserve the independent six-hour sampler state across full snapshot rebuilds.
        "gdelt_events_sampling": previous.get("gdelt_events_sampling", {}),
        "translation_cache": update_cache(previous, news, polymarket),
        "english_translation_cache": english_cache,
        "score":         score,
        "pizza":         pizza_shops,
        "pizza_summary": pizza["summary"],
        "pizza_index":   pizza_index,
        "pizza_events":  pizza["events"],
        "pizza_log":     pizza.get("log", previous.get("pizza_log")),
        "polymarket":    polymarket,
        "kalshi":        kalshi,
        "finance":       finance,
        "fred":          fred,
        "aviation":      aviation,
        "firms":         firms,
        "eonet":         eonet[:20],
        "gdelt":         gdelt,
        "gdelt_events":  gdelt_events,
        "news":          news,
        "news_sampling": news_sampling,
        "food":          food,
        "food_hist":     food_hist,
        "strat":         strat,
        "strat_hist":    strat_hist,
        "tw_news":       tw_news,
        "pla":           pla,
        "usda":          usda,
        "wikipedia":     wikipedia,
        "notams":        notams,
        "notam_baseline": notam_baseline,
        "firms_baseline": firms_baseline,
        "nuclear_seismic": nuclear_seismic,
        "bars":          bars,
        "popular_times": popular_times,
        "venue_hours":   stored_venue_hours(),
        "regions":       regions,
        "region_watch":  region_watch,
        "sources": {
            "pizza":      "https://besttime.app/",
            "polymarket": "https://gamma-api.polymarket.com/",
            "aviation":   "https://api.adsb.lol/v2/mil",
            "firms":      "https://firms.modaps.eosdis.nasa.gov/",
            "eonet":      "https://eonet.gsfc.nasa.gov/",
            "gdelt":      "https://www.gdeltproject.org/",
            "food":       "https://comtradeapi.un.org/",
            "usgs":       "https://earthquake.usgs.gov/",
            "bars":       "https://besttime.app/",
            "wikipedia":  "https://wikimedia.org/api/rest_v1/",
            "notam":      "https://notams.aim.faa.gov/",
        },
    }

    from taiwan_insights import build as build_taiwan_insights
    output["taiwan_insight"] = build_taiwan_insights(output, previous.get("taiwan_insight"))

    DATA_DIR.mkdir(parents=True, exist_ok=True)

    from trade_quality import enrich
    enrich(output)
    from data_quality import source_health
    output["source_health"] = source_health(output)

    # 推播：更新完成後按時段去重回報 + 異常（未設定 Secrets 則自動跳過）；狀態寫回 _notify
    try:
        if os.environ.get("WARHUB_NO_NOTIFY") == "1":
            raise RuntimeError("notifications disabled for local verification")
        from alerts import run_notifications
        import os as _os
        force_test = (_os.environ.get("TEST_PUSH", "").strip().lower()
                      in ("1", "true", "yes", "on"))
        output["_notify"] = await run_notifications(
            output, prev_notify, prev_level, force_test=force_test)
    except Exception as e:
        if prev_notify:
            output["_notify"] = prev_notify
        log.warning(f"notify skipped: {type(e).__name__}")

    DATA_FILE.write_text(json.dumps(output, ensure_ascii=False, indent=2), encoding="utf-8")

    open_count = sum(1 for s in pizza_shops if s["is_open"])
    log.info(f"Wrote {DATA_FILE.name} - "
             f"pizza_index={pizza_index}, pizza_level={pizza_level}, "
             f"open_shops={open_count}/{len(pizza_shops)}, "
             f"combined={score['combined_score']} [{score['alert_level']}]")


if __name__ == "__main__":
    asyncio.run(main())

