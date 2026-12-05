"""Carry the pizza quick update's fields onto the newest data.json before committing.

save: read the fields the quick update wrote (and venue_hours.json) into a state file.
apply: write them onto the current checkout's data.json (after a reset to origin/main), leaving every
other field, including updated_at, the WPI and the history, as the last full collection wrote them.
A state older than the snapshot's own pizza reading is not applied. With --newer-only (used by the full
update, whose own pizza fields were just rebuilt), a state is applied only when its reading is strictly
newer: an equal reading means the full run already aged it out, and restoring it would show hours-old live
values as current.
"""
import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data" / "data.json"
HOURS = ROOT / "data" / "venue_hours.json"
FIELDS = ("pizza", "pizza_summary", "pizza_index", "pizza_events", "bars", "popular_times", "venue_hours",
          "pizza_updated_at")
NOTIFY_FIELDS = ("pizza_pending", "pizza_alerted", "telegram_retry_at")


def save(state_path):
    data = json.loads(DATA.read_text(encoding="utf-8"))
    state = {"fields": {k: data.get(k) for k in FIELDS},
             "notify": {k: (data.get("_notify") or {}).get(k) for k in NOTIFY_FIELDS},
             "hours": json.loads(HOURS.read_text(encoding="utf-8")) if HOURS.exists() else None}
    Path(state_path).write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")


def _reading(popular):
    popular = popular or {}
    return (popular.get("fetched_at") or "", popular.get("attempted_at") or "")


def apply(state_path, newer_only=False):
    state = json.loads(Path(state_path).read_text(encoding="utf-8"))
    data = json.loads(DATA.read_text(encoding="utf-8"))
    mine = _reading(state["fields"].get("popular_times"))
    theirs = _reading(data.get("popular_times"))
    if theirs > mine or (newer_only and theirs >= mine):
        print("snapshot already holds the same or a newer pizza reading; nothing applied")
        return
    data.update(state["fields"])
    notify = dict(data.get("_notify") or {})
    notify.update(state["notify"])
    data["_notify"] = notify
    DATA.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    if state.get("hours"):
        HOURS.write_text(json.dumps(state["hours"], ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("action", choices=("save", "apply"))
    ap.add_argument("--state", required=True)
    ap.add_argument("--newer-only", action="store_true", help="apply only a strictly newer pizza reading")
    args = ap.parse_args()
    if args.action == "save":
        save(args.state)
    else:
        apply(args.state, args.newer_only)
