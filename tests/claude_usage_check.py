"""claude_usage.py: windows, limit readings and pace on made-up transcripts. Run:
cd ~/Development && python3 procmon/tests/claude_usage_check.py"""
import json, os, sys, tempfile
from datetime import datetime, timedelta, timezone
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
os.environ.pop("PROCMON_CLAUDE_WINDOW_LIMIT", None)
os.environ["PROCMON_AHIA_STATE"] = os.path.join(tempfile.mkdtemp(), "ahia.json")   # never the real ahïa link
from procmon import claude_plan
claude_plan.FILE = "/nonexistent/plan.json"          # not the owner's real readings
from procmon import claude_usage as cu

MODEL = "claude-sonnet-5-5"                     # $10 per million output tokens, so 100k output = $1


def reply(t, dollars, mid, sid="s1"):
    return {"type": "assistant", "timestamp": t.isoformat().replace("+00:00", "Z"), "sessionId": sid,
            "message": {"id": mid, "model": MODEL, "usage": {"input_tokens": 0, "output_tokens": int(dollars * 100_000)}}}


def hit(t, text):
    return {"type": "assistant", "error": "rate_limit", "timestamp": t.isoformat().replace("+00:00", "Z"),
            "message": {"model": "<synthetic>", "content": [{"type": "text", "text": text}]}}


now = datetime.now(timezone.utc).replace(microsecond=0)
base = cu._floor(now - timedelta(days=2))
old_start = base                                # first reply at base+3 min floors back to base
reset_text = (old_start + cu.WINDOW).astimezone(cu.ET).strftime("%-I:%M%p").lower()

with tempfile.TemporaryDirectory() as root:
    proj = os.path.join(root, "-Users-me-Development-pomtrader")
    os.makedirs(os.path.join(proj, "abc", "subagents"))
    rows = [
        reply(base + timedelta(minutes=3), 20, "m1"),
        reply(base + timedelta(minutes=60), 5, "m2"),          # an early copy of m2's usage ...
        reply(base + timedelta(minutes=60), 40, "m2"),         # ... and the final one: counted once, at $40
        hit(base + timedelta(minutes=90), f"You've hit your session limit · resets {reset_text} (America/New_York)"),
        reply(base + timedelta(minutes=100), 3, "m3"),         # after the hit: in the window, not in the reading
        reply(now - timedelta(minutes=50), 10, "m4", "s2"),    # the open window
    ]
    with open(os.path.join(proj, "s1.jsonl"), "w") as f:
        f.write("\n".join(json.dumps(r) for r in rows) + "\n")
        f.write('{"type": "assistant", "half a line')         # still being written: skipped until it ends
    other = os.path.join(root, "-Users-me-Development-forkast")
    os.makedirs(os.path.join(other, "xyz", "subagents"))
    with open(os.path.join(other, "xyz", "subagents", "a.jsonl"), "w") as f:
        f.write(json.dumps(reply(now - timedelta(minutes=10), 15, "m5", "s3")) + "\n")

    cu.PROJECTS = root
    cu._files.clear(); cu._responses.clear(); cu._hits.clear()
    cu.refresh()
    ws = cu.windows()
    assert len(ws) == 2, ws
    old, cur = ws
    assert old["start"] == old_start and old["end"] == old_start + cu.WINDOW, (old["start"], old["end"])
    assert abs(old["used"] - 63) < 1e-6 and old["responses"] == 3          # m2 once, m3 after the hit included
    assert abs(old["used_at_hit"] - 60) < 1e-6 and old["kind"] == "5-hour"
    lim = cu.limit_estimate(ws)
    assert abs(lim["limit"] - 60) < 1e-6 and len(lim["readings"]) == 1, lim
    assert cu.limit_estimate(ws, override="90")["limit"] == 90

    assert cur["start"] == cu._floor(now - timedelta(minutes=50))
    assert set(cur["projects"]) == {"pomtrader", "forkast"}, dict(cur["projects"])   # subagent files count too
    assert abs(cur["used"] - 25) < 1e-6 and len(cur["sessions"]) == 2

    # pace: $15 in the last 30 min = $30/h; $35 of room left, so the limit comes ~70 min from now, well before the reset
    p = cu.pace(now=now, ws=ws, limit=60)
    assert p["open"] and abs(p["rate_now"] - 30) < 1e-6 and abs(p["room"] - 35) < 1e-6, p
    hit_at = datetime.fromisoformat(p["hit_at"])
    assert abs((hit_at - (now + timedelta(minutes=70))).total_seconds()) < 2, p["hit_at"]
    assert "hit the limit" in p["advice"][0] and "ease to about" in p["advice"][1], p["advice"]
    left_h = (cur["end"] - now).total_seconds() / 3600
    assert abs(p["need_rate"] - 35 / left_h) < 1e-6

    # a big limit: on pace to leave some unused, so the advice is to use more
    p = cu.pace(now=now, ws=ws, limit=1000)
    assert "hit_at" not in p and "leaving $" in p["advice"][0] and "To use it all" in p["advice"][1], p["advice"]

    # idle 40 min: the pace is 0, not slow, and the advice says nothing is running
    p = cu.pace(now=now + timedelta(minutes=30), ws=ws, limit=1000)
    assert p["rate_now"] == 0 and p["advice"][0].startswith("Nothing running"), p["advice"]

    # no window open: what the next one is worth
    p = cu.pace(now=cur["end"] + timedelta(minutes=5), ws=ws, limit=60)
    assert not p["open"] and "$60" in p["advice"][1], p

    # the whole report serializes
    json.dumps(cu.report(now=now), default=None)

    # the pill: this window's share of a $60 limit is 25/60
    os.environ["PROCMON_CLAUDE_WINDOW_LIMIT"] = "60"
    s = cu.summary(now=now)
    assert s["open"] and abs(s["pct"] - 25 / 60 * 100) < 1e-6 and "42% of the limit" in s["line"], s
    assert s["reset_in"].endswith("m") and "limit comes at" in s["sub"], s
    os.environ.pop("PROCMON_CLAUDE_WINDOW_LIMIT")

    # Haiku tips: due only near the reset with a lot unused, asked once per window, never without a key
    near = cur["end"] - timedelta(minutes=60)
    quiet = cu.pace(now=near, ws=ws, limit=1000)                  # idle for a while: pace 0, ~$975 unused
    assert cu.tip_due(quiet, 1000) and not cu.tip_due(cu.pace(now=near, ws=ws, limit=30), 30)
    assert not cu.tip_due(cu.pace(now=now, ws=ws, limit=1000), 1000)          # 4h left: too early
    key_was = os.environ.pop("ANTHROPIC_API_KEY", None)
    t = cu.tip_for(quiet, ws, 1000, near)
    assert t and not t["pending"] and "ANTHROPIC_API_KEY" in t["error"] and quiet["start"] not in cu._tips

    class _Msgs:
        calls = []
        def create(self, **kw):
            self.calls.append(kw)
            block = type("B", (), {"type": "text", "text": "1. Run /process-issues in pomtrader\n- Start a test-suite fix\n• Review the open PR\nextra"})
            return type("M", (), {"content": [block], "usage": type("U", (), {"input_tokens": 900, "output_tokens": 80})})
    fake = type(sys)("anthropic")
    fake.Anthropic = lambda **kw: type("C", (), {"messages": _Msgs()})()
    sys.modules["anthropic"] = fake
    os.environ["ANTHROPIC_API_KEY"] = "test-key"
    t = cu.tip_for(quiet, ws, 1000, near)
    assert t["pending"]
    for _ in range(50):
        if not cu._tips[quiet["start"]]["pending"]:
            break
        import time; time.sleep(0.05)
    t = cu.tip_for(quiet, ws, 1000, near)
    assert t["text"].split("\n") == ["Run /process-issues in pomtrader", "Start a test-suite fix", "Review the open PR"], t
    assert t["cost"] and len(_Msgs.calls) == 1 and _Msgs.calls[0]["model"] == "claude-haiku-5-5"
    assert "resets in 60 minutes" in _Msgs.calls[0]["messages"][0]["content"]
    cu.tip_for(quiet, ws, 1000, near)
    assert len(_Msgs.calls) == 1                                   # once per window
    os.environ.pop("ANTHROPIC_API_KEY")
    if key_was:
        os.environ["ANTHROPIC_API_KEY"] = key_was
    del sys.modules["anthropic"]

    # the reset a limit message names, after the hit, in New York time
    t = datetime(2026, 12, 4, 20, 0, tzinfo=timezone.utc)                    # 3pm ET
    assert cu._reset_at(t, "resets 9:10pm (America/New_York)") == datetime(2026, 12, 5, 2, 10, tzinfo=timezone.utc)
    assert cu._reset_at(t, "resets 2pm") == datetime(2026, 12, 5, 19, 0, tzinfo=timezone.utc)   # already past: tomorrow
    assert cu._reset_at(t, "no time here") is None

# prices (12/27: replies on Opus 5.6 and Sonnet 5.6 had none, so the page said 0% and $0)
from procmon import ai_recap, ai_usage as au
M = 1_000_000
assert au.cost_of("claude-opus-5-6", M, M, 0, M, 0) == 24.2 and au.cost_of("claude-sonnet-5-6", M, M, 0, M, 0) == 12.1
assert au.claude_code_cost("claude-opus-5-6", {"cache_creation_input_tokens": M, "cache_creation": {"ephemeral_1h_input_tokens": M}}) == 8
assert au.claude_code_cost("claude-opus-5-6", {"cache_creation_input_tokens": M}) == 5
assert au.cost_of("claude-haiku-5-5", M, 0, 0, 0, 0) == 0.1 and au.cost_of("claude-haiku-5-5", M, 0, 0, 0, 0, one_call=True) == 0.5
assert au.is_free("ahia", "x") and au.is_free("127.0.0.1", "tiny-vl") and not au.is_free("127.0.0.1", "claude-opus-5-6")
assert not au.is_free("anthropic", "new") and not au.is_free(None, "new") and not au.is_free("8.8.8.8", "new")

# a model with no price is said to be missing, never shown as 0% or $0
_now = datetime(2026, 12, 27, 18, 0, tzinfo=timezone.utc)
_was = cu.refresh, cu.windows, cu.limit_estimate, cu.tip_for
try:
    cu.refresh, cu.tip_for = (lambda: None), (lambda *a, **k: None)
    cu.limit_estimate = lambda ws=None, override=None: {"limit": 100.0, "basis": "test", "readings": []}
    for used, pct, line in ((0.0, None, "isn't known"), (30.0, 30.0, "At least 30% of the limit")):
        w = {"start": _now - timedelta(hours=2), "end": _now + timedelta(hours=3), "used": used, "responses": 9, "unpriced": 4,
             "no_price": {"claude-new-9"}, "models": {}, "projects": {}, "sessions": {"a"}, "times": [(_now, used)], "hit": None}
        cu.windows = lambda w=w: [w]
        s = cu.summary(_now)
        assert s["pct"] == pct and line in s["line"] and "claude-new-9" in s["sub"], s
finally:
    cu.refresh, cu.windows, cu.limit_estimate, cu.tip_for = _was
assert ai_recap._cc({"total": 0, "models": {"m": {"unpriced": 3}}}) == "not known"
assert ai_recap._cc({"total": 5, "models": {"m": {"unpriced": 3}}}).endswith("or more")
assert "or more" not in ai_recap._cc({"total": 5, "models": {"m": {"unpriced": 0}}})

print("claude_usage ok")
