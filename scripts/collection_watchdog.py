"""Backup trigger for the full data update when the owner's external scheduler stops.

The full update (update-data.yml) is started by the owner's external scheduler (cron-job.org) about every
2-3 hours; GitHub's own cron rarely fires in this repository. The hourly pizza relay runs this check each
round: when data.json is older than STALE_AFTER, it dispatches update-data.yml itself (which ends by starting
a new relay, so updates keep going on their own) and tells the owner once per ALERT_EVERY on Telegram.
State (last backup dispatch / alert) is kept in data/watchdog.json. Tokens are never printed.

It also watches the paid live pizza source, so a silent outage like 2026-12-01 (Apify run "succeeded" with
0 items for days) reaches the owner within hours: when data.json pizza_summary.source_issue is set (two
failed runs in a row, no good run for 26 hours, monthly cap, missing token) it sends one Telegram message
per PIZZA_ALERT_EVERY and per new issue. About once a day it reads the Apify account's monthly usage
(read-only, free) and warns at CREDIT_WARN of the plan limit.
"""
import json
import os
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "data.json"
STATE = ROOT / "data" / "watchdog.json"
STALE_AFTER = timedelta(hours=3)          # the external scheduler's longest normal gap is about 2.6 hours
DISPATCH_EVERY = timedelta(minutes=110)   # same spacing as the update's own guard
ALERT_EVERY = timedelta(hours=12)
PIZZA_ALERT_EVERY = timedelta(hours=12)
CREDIT_CHECK_EVERY = timedelta(hours=4)    # free read; fetch_data paces paid runs on it
CREDIT_WARN = 0.8                         # warn at 80% of the Apify monthly limit
ISSUE_TEXT = {
    "error": "最近 {n} 次付費查詢都失敗（{detail}）",
    "stale": "超過 26 小時沒有成功取得資料",
    "monthly_cap": "本月 Apify 查詢次數已到上限，暫停查詢",
    "budget_stop": "本月 Apify 花費已接近免費額度，暫停查詢到下個月",
    "no_token": "沒有設定 APIFY_TOKEN",
}


def _time(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except ValueError:
        return None


def decide(now, updated_at, state):
    """(dispatch, alert, age) for this check; nothing happens when the snapshot time is unknown."""
    updated = _time(updated_at)
    if updated is None:
        return False, False, None
    age = now - updated
    if age < STALE_AFTER:
        return False, False, age
    last = _time((state or {}).get("last_dispatch_at"))
    dispatch = last is None or now - last >= DISPATCH_EVERY
    alerted = _time((state or {}).get("last_alert_at"))
    alert = dispatch and (alerted is None or now - alerted >= ALERT_EVERY)
    return dispatch, alert, age


def pizza_decide(now, issue, state):
    """(alert, key) for the live pizza source: alert on a new kind of issue at once, on the same one every
    PIZZA_ALERT_EVERY; no issue clears the remembered key so a later fault alerts again."""
    if not isinstance(issue, dict) or not issue.get("kind"):
        return False, None
    key = f"{issue['kind']}:{issue.get('since') or ''}"
    last = _time((state or {}).get("pizza_alert_at"))
    same = (state or {}).get("pizza_alert_key") == key
    return (not same) or last is None or now - last >= PIZZA_ALERT_EVERY, key


def pizza_text(issue):
    msg = ISSUE_TEXT.get(issue.get("kind"), "狀態異常").format(n=issue.get("errors_in_row", "?"), detail=issue.get("detail", "?"))
    return (f"⚠️ WARHUBS 披薩即時人流：{msg}。\n網站已標示「即時人流來源異常」，不會顯示假數字。\n"
            "查原因：GitHub Actions →「Apify popular-times probe」，勾 last_log（免費，不新開執行）。")


def credit_decide(now, state):
    last = _time((state or {}).get("credit_checked_at"))
    return last is None or now - last >= CREDIT_CHECK_EVERY


def apify_usage(token):
    """(used USD, limit USD) this billing month from Apify's read-only limits endpoint; None when unreadable."""
    req = urllib.request.Request("https://api.apify.com/v2/users/me/limits", headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = (json.loads(resp.read()) or {}).get("data") or {}
    used = (data.get("current") or {}).get("monthlyUsageUsd")
    limit = (data.get("limits") or {}).get("maxMonthlyUsageUsd")
    if isinstance(used, (int, float)) and isinstance(limit, (int, float)) and limit > 0:
        return float(used), float(limit)
    return None


def _send(text):
    bot, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if not (bot and chat) or os.environ.get("WARHUB_NO_NOTIFY", "0") in ("1", "true"):
        return False
    _post(f"https://api.telegram.org/bot{bot}/sendMessage", {"chat_id": chat, "text": text}, {})
    return True


def check_pizza(now, snapshot, state):
    """Live pizza source and Apify credit checks; updates state in place, returns True when it changed."""
    changed = False
    issue = ((snapshot or {}).get("pizza_summary") or {}).get("source_issue")
    alert, key = pizza_decide(now, issue, state)
    if key is None and state.get("pizza_alert_key"):
        state.pop("pizza_alert_key", None); changed = True
    if alert:
        try:
            if _send(pizza_text(issue)):
                state.update(pizza_alert_at=now.isoformat(), pizza_alert_key=key); changed = True
                print("watchdog: owner alerted about the pizza source")
        except Exception as e:
            print(f"watchdog: pizza alert failed ({type(e).__name__})")
    token = os.environ.get("APIFY_TOKEN", "").strip()
    if token and credit_decide(now, state):
        state["credit_checked_at"] = now.isoformat(); changed = True
        try:
            usage = apify_usage(token)
        except Exception as e:
            usage = None
            print(f"watchdog: Apify usage unreadable ({type(e).__name__})")
        if usage:
            used, limit = usage
            state["apify_usage"] = {"used_usd": round(used, 3), "limit_usd": round(limit, 2), "checked_at": now.isoformat()}
            print(f"watchdog: Apify usage ${used:.2f} of ${limit:.2f}")
            month = now.strftime("%Y-%m")
            if used >= CREDIT_WARN * limit and state.get("credit_warned_month") != month:
                try:
                    if _send(f"⚠️ WARHUBS：Apify 本月已用 ${used:.2f}／${limit:.2f}（{used / limit:.0%}）。"
                             "用完後披薩即時人流會停到下個月；可到 Apify 檢查用量或調整查詢次數。"):
                        state["credit_warned_month"] = month
                except Exception as e:
                    print(f"watchdog: credit alert failed ({type(e).__name__})")
    return changed


def _post(url, payload, headers):
    req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                 headers={"Content-Type": "application/json", **headers})
    with urllib.request.urlopen(req, timeout=30) as resp:
        return resp.status


def dispatch_update(repo, token):
    url = f"https://api.github.com/repos/{repo}/actions/workflows/update-data.yml/dispatches"
    return _post(url, {"ref": "main"}, {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})


def alert_owner(bot, chat, hours):
    text = (f"⚠️ WARHUBS 主資料已 {hours:.1f} 小時沒有更新，外部排程（cron-job.org）可能停了。\n"
            "已自動補跑一次主更新，之後會由接力自動繼續；有空時請確認 cron-job.org 的任務是否仍在執行。")
    url = f"https://api.telegram.org/bot{bot}/sendMessage"
    return _post(url, {"chat_id": chat, "text": text}, {})


def main():
    now = datetime.now(timezone.utc)
    try:
        snapshot = json.loads(DATA.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        snapshot = {}
    updated_at = snapshot.get("updated_at") if isinstance(snapshot, dict) else None
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    dispatch, alert, age = decide(now, updated_at, state)
    hours = age.total_seconds() / 3600 if age is not None else None
    print(f"watchdog: data age {hours:.2f} h" if hours is not None else "watchdog: data time unknown")
    pizza_changed = check_pizza(now, snapshot if isinstance(snapshot, dict) else {}, state)
    if not dispatch:
        if pizza_changed:
            STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return
    repo, token = os.environ.get("GITHUB_REPOSITORY", ""), os.environ.get("GH_TOKEN", "")
    try:
        dispatch_update(repo, token)
        state["last_dispatch_at"] = now.isoformat()
        print("watchdog: backup update dispatched")
    except Exception as e:  # never print the request (it carries the token)
        print(f"watchdog: dispatch failed ({type(e).__name__})")
        return
    bot, chat = os.environ.get("TELEGRAM_BOT_TOKEN", ""), os.environ.get("TELEGRAM_CHAT_ID", "")
    if alert and bot and chat and os.environ.get("WARHUB_NO_NOTIFY", "0") not in ("1", "true"):
        try:
            alert_owner(bot, chat, hours)
            state["last_alert_at"] = now.isoformat()
            print("watchdog: owner alerted")
        except Exception as e:
            print(f"watchdog: alert failed ({type(e).__name__})")
    STATE.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    sys.exit(main())
