"""Backup trigger for the full data update when the owner's external scheduler stops.

The full update (update-data.yml) is started by the owner's external scheduler (cron-job.org) about every
2-3 hours; GitHub's own cron rarely fires in this repository. The hourly pizza relay runs this check each
round: when data.json is older than STALE_AFTER, it dispatches update-data.yml itself (which ends by starting
a new relay, so updates keep going on their own) and tells the owner once per ALERT_EVERY on Telegram.
State (last backup dispatch / alert) is kept in data/watchdog.json. Tokens are never printed.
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
        updated_at = json.loads(DATA.read_text(encoding="utf-8")).get("updated_at")
    except (OSError, ValueError):
        updated_at = None
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    dispatch, alert, age = decide(now, updated_at, state)
    hours = age.total_seconds() / 3600 if age is not None else None
    print(f"watchdog: data age {hours:.2f} h" if hours is not None else "watchdog: data time unknown")
    if not dispatch:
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
