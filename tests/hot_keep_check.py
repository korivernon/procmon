"""A linked computer starts its hot/hot program again when it has ended (12/31: nothing did, and Top Gun's site stayed down until it
was started by hand). Starts nothing real and uses a folder of its own.
    cd ~/Development && python3.11 -m procmon.tests.hot_keep_check"""
import os
import sys
import tempfile
import time
import types
from pathlib import Path

os.environ.update(PROCMON_HUB_URL="http://127.0.0.1:9", PROCMON_HUB_TOKEN="scratch")
from procmon import hot, link  # noqa: E402

tmp = Path(tempfile.mkdtemp())
(tmp / "check.json").write_text("{}")
hot._dir = lambda: tmp
link.link_loop = lambda app: None
began = []


def popen(cmd, **kw):
    began.append(cmd)
    return types.SimpleNamespace(pid=os.getpid(), wait=lambda: None)


hot.subprocess = types.SimpleNamespace(Popen=popen, DEVNULL=-3)
real, hot.time = time, types.SimpleNamespace(time=time.time, sleep=lambda s: real.sleep(0.05))
link.start(None)
real.sleep(1)
assert len(began) == 1 and began[0][1:] == ["-m", "procmon.hot", "run", "check"], began       # started, and only once while it runs
(tmp / "check.status").write_text('{"runner": [999999, 1]}')                                   # it ended
real.sleep(1)
assert len(began) == 2, began
print("ok", flush=True)
os._exit(0)
