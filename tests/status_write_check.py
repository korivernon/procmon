"""The little files that say how things stand are written and read at the same moment by two programs. Windows refuses that now and then,
and the first refusal used to end the program behind Top Gun's site (1/1/2027, 2:17). On Windows this does it for real; elsewhere the
refusal is made up. Uses a folder of its own.
    cd ~/Development && python3.11 -m procmon.tests.status_write_check [seconds]"""
import os
import subprocess
import sys
import tempfile
import time
import types
from pathlib import Path

from procmon import hot, move

if sys.argv[1:2] == ["reader"]:                         # the other program: reads it over and over
    f, end, empty, n = Path(sys.argv[2]), time.time() + float(sys.argv[3]), 0, 0
    while time.time() < end:
        n += 1
        empty += not move._read(f)
        time.sleep(0.005)                               # far busier than procmon, which looks every ten seconds
    print(n, empty)
    sys.exit()

tmp = Path(tempfile.mkdtemp())
f, secs = tmp / "toy.status", float(sys.argv[1]) if len(sys.argv) > 1 else 5
move._write(f, {"n": 0})

# ---- two readers against one writer
readers = [subprocess.Popen([sys.executable, "-m", "procmon.tests.status_write_check", "reader", str(f), str(secs)], stdout=subprocess.PIPE, text=True,
                            cwd=Path(move.__file__).resolve().parents[1]) for _ in range(2)]
n = refused = 0
real = os.replace


def counting(a, b):
    global refused
    try:
        real(a, b)
    except PermissionError:
        refused += 1
        raise


os.replace = counting
while any(r.poll() is None for r in readers):
    n += 1
    move._write(f, {"n": n})
    time.sleep(0.002)
os.replace = real
for r in readers:
    reads, empty = map(int, r.communicate()[0].split())
    assert r.returncode == 0 and reads and not empty, (reads, empty)
print(f"{n} writes, {refused} refused by Windows and tried again, none lost")

# ---- refused a few times, then for good
move.TRIES, times = 20, []


def refuse(upto):
    def go(a, b):
        times.append(1)
        if len(times) <= upto:
            raise PermissionError(13, "Access is denied")
        real(a, b)
    return go


os.replace = refuse(3)
move._write(f, {"after": "three"})
assert move._read(f) == {"after": "three"} and len(times) == 4

r = types.SimpleNamespace(project="toy", connector=None, apps=[], why="")
hot._dir = lambda: tmp
times, os.replace = [], refuse(10 ** 6)
hot.Runner.say(r)                                       # it can't be written at all: said, and the program goes on
assert move._read(f) == {"after": "three"}
os.replace = real
hot.Runner.say(r)
assert move._read(f)["runner"][0] == os.getpid()
print("ok")
