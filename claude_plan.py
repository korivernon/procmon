# -----------------------------------------------------------------------------
# File:        claude_plan.py
# Description: Claude's own reading of the plan's limits (the 5-hour window and the week), and where they stand now.
#
#              Claude Code's transcripts say what was used, not what the plan allows. The Claude app knows the real
#              percentages; a Claude session hands them over with
#                  python3.11 -m procmon.claude_plan save '{"five_hour": {"percent": 25, "resets_at": "...Z"},
#                                                           "weekly": {"percent": 27, "resets_at": "...Z"}}'
#              Between readings the percentage moves with the transcripts: use since the reading, at the dollars a
#              percent was worth then. Use outside this Mac shows only at the next reading.
# -----------------------------------------------------------------------------
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timedelta, timezone

FILE = os.path.expanduser("~/.config/procmon/claude_plan.json")
KEEP = 60
LENGTH = {"five_hour": timedelta(hours=5), "weekly": timedelta(days=7)}
MIN_PERCENT = 5                     # a whole-number percentage below this says too little about the limit
RECENT = 5


def _when(s):
    t = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    return t if t.tzinfo else t.replace(tzinfo=timezone.utc)


def readings() -> list:
    try:
        with open(FILE) as f:
            rows = json.load(f)
        return rows if isinstance(rows, list) else []
    except (OSError, ValueError):
        return []


def save(reading: dict, now=None) -> dict:
    now = now or datetime.now(timezone.utc)
    row = {"at": now.isoformat()}
    for k in LENGTH:
        v = reading.get(k)
        if v:
            pct = float(v["percent"])
            if not 0 <= pct <= 1000:
                raise ValueError(f"{k}: {pct} isn't a percentage")
            row[k] = {"percent": pct, "resets_at": _when(v["resets_at"]).isoformat()}
    if len(row) == 1:
        raise ValueError("no five_hour or weekly reading")
    os.makedirs(os.path.dirname(FILE), exist_ok=True)
    tmp = f"{FILE}.{os.getpid()}.tmp"
    with open(tmp, "w") as f:
        json.dump((readings() + [row])[-KEEP:], f, indent=1)
    os.replace(tmp, FILE)
    return row


def limits(kind: str, used_between) -> list:
    """What the whole limit was worth in API-price dollars at each recent reading, oldest first."""
    out = []
    for r in readings():
        v = r.get(kind)
        if not v or v["percent"] < MIN_PERCENT:
            continue
        at = _when(r["at"])
        used = used_between(_when(v["resets_at"]) - LENGTH[kind], at)
        if used > 0:
            out.append({"at": at, "used": used / v["percent"] * 100})
    return out[-RECENT:]


def standing(kind: str, used_between, now=None) -> dict | None:
    """The percentage now: the last reading plus the use since. None with no reading to go on."""
    now = now or datetime.now(timezone.utc)
    last = next((r for r in reversed(readings()) if r.get(kind)), None)
    if not last:
        return None
    at, pct, reset = _when(last["at"]), last[kind]["percent"], _when(last[kind]["resets_at"])
    since, worth = at, limits(kind, used_between)
    if now >= reset:                                   # that window is over: the use since counts from the new one
        if kind != "weekly":
            return None
        while now >= reset:
            since, reset = reset, reset + LENGTH[kind]
        pct = 0.0
    if worth:
        pct += used_between(since, now) / worth[-1]["used"] * 100
    elif since != at:
        return None
    return {"percent": round(min(pct, 100.0), 1), "reset": reset, "read_at": at}


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "save":
        print(json.dumps(save(json.loads(sys.argv[2]))))
    else:
        sys.exit("usage: python -m procmon.claude_plan save '{\"weekly\": {\"percent\": 27, \"resets_at\": \"...\"}}'")
