"""Claude's own limit readings, carried forward with the use since. Run: python3.11 -m procmon.tests.claude_plan_check"""
import tempfile
from datetime import datetime, timedelta, timezone

from procmon import claude_plan as cp

cp.FILE = tempfile.mkdtemp() + "/plan.json"
T = datetime(2026, 12, 28, 5, 0, tzinfo=timezone.utc)
reset = T + timedelta(days=4)
spend = [(T - timedelta(days=1), 270.0)]                      # $270 this week at the reading
used = lambda a, b: sum(d for t, d in spend if a <= t < b)
assert cp.standing("weekly", used, T) is None                 # no reading: nothing is made up
cp.save({"weekly": {"percent": 27, "resets_at": reset.isoformat()}}, T)
assert cp.standing("weekly", used, T)["percent"] == 27
spend.append((T + timedelta(hours=1), 50.0))                  # $1,000 a week, so $50 is 5%
assert cp.standing("weekly", used, T + timedelta(hours=2))["percent"] == 32
later = cp.standing("weekly", used, reset + timedelta(hours=1))
assert later["percent"] == 0 and later["reset"] == reset + timedelta(days=7)
cp.save({"five_hour": {"percent": 2, "resets_at": (T + timedelta(hours=2)).isoformat()}}, T)
assert cp.limits("five_hour", used) == []                     # 2% says too little about the limit
assert cp.standing("five_hour", used, T + timedelta(hours=3)) is None
for bad in ({}, {"weekly": {"percent": -1, "resets_at": reset.isoformat()}}):
    try:
        cp.save(bad, T); raise SystemExit("took a bad reading")
    except ValueError:
        pass
print("claude_plan ok")
