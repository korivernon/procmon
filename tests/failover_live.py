"""For real, on a live site: takes the main computer (Windows) out of a project's shared tunnel for 30 seconds and counts what visitors get.
Ask the owner first: a few seconds of errors are possible.
    cd ~/Development && python3.11 -m procmon.tests.failover_live topgun-towing          only looks whether it could run
    cd ~/Development && python3.11 -m procmon.tests.failover_live topgun-towing --go     does it"""
import collections
import json
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

HELM = [sys.executable, str(Path.home() / "Development/helm/tools/helmctl.py"), "exec"]
project, go = sys.argv[1], "--go" in sys.argv
s = json.loads((Path.home() / f".config/procmon/moves/standby/{project}.json").read_text())
url = f"https://{s['host']}/"


def far(computer, command, timeout=60):
    r = subprocess.run([*HELM, computer, "--timeout", str(timeout), command], capture_output=True, text=True, timeout=timeout + 30)
    return r.stdout.strip()


def count():
    """Visits the second computer's connector has carried."""
    return far(s["to"], f'''python3 -c "
import glob,json,os,re,urllib.request,subprocess
p=json.load(open(os.path.expanduser('~/.config/procmon/moves/hot/{project}.status')))
c=p['connector'][0]; o=subprocess.run(['ss','-ltnp'],capture_output=True,text=True).stdout
port=re.search(r'127\\.0\\.0\\.1:(\\d+)\\s.*pid=%d,'%c,o)[1]
t=urllib.request.urlopen('http://127.0.0.1:%s/metrics'%port).read().decode()
print(p['in'], int(float(re.search(r'^cloudflared_tunnel_total_requests (\\S+)',t,re.M)[1])))"''')


def visit(n):
    try:
        with urllib.request.urlopen(urllib.request.Request(f"{url}?t={n}", headers={"User-Agent": "procmon"}), timeout=10) as r:
            return r.status
    except urllib.error.HTTPError as e:
        return e.code
    except OSError:
        return 0


STATUS = f"$env:USERPROFILE\\.config\\procmon\\moves\\hot\\{project}.status"
QUIET = "$ProgressPreference='SilentlyContinue'; "


def main_side():
    """[in the tunnel, knows how to step out]"""
    return far(s["from"], QUIET + f'$j = Get-Content "{STATUS}" | ConvertFrom-Json; "$($j.in) $($j.out)"').split()


before, there = count(), main_side()
sides = {n: x["ok"] for n, x in s["hot"].get("sides", {}).items()}
fine = (s["hot"].get("status") == "on" and len(sides) == 2 and all(sides.values()) and before.startswith("True") and there == ["True", "True"]
        and [visit(i) for i in range(5)] == [200] * 5)
print("both:", sides, "| second in the tunnel, visits so far:", before, "| main in the tunnel, can step out:", there, "| ready:", fine)
if not fine or not go:
    sys.exit(0 if fine else 1)

# The program there takes its own connector out for 30 s and puts it back (hot._out). This only asks, and notes what it says.
ASK = QUIET + f'''$at = "{STATUS}" -replace "status$", "out"
$t0 = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000
[IO.File]::WriteAllText($at, ($t0 + 30).ToString([Globalization.CultureInfo]::InvariantCulture))
$left = $null; $back = $null
while ($true) {{ $now = [DateTimeOffset]::UtcNow.ToUnixTimeMilliseconds() / 1000 - $t0
  try {{ $j = Get-Content "{STATUS}" -ErrorAction Stop | ConvertFrom-Json }} catch {{ $j = $null }}
  if ($j) {{ if (-not $j.in -and $left -eq $null) {{ $left = $now }}; if ($j.in -and $left -ne $null) {{ $back = $now; break }} }}
  if ($now -gt 70) {{ break }}; Start-Sleep -Milliseconds 300 }}
Remove-Item $at -ErrorAction SilentlyContinue
ConvertTo-Json @{{left=$left; back=$back}} -Compress'''
said, start, got = [], time.time(), []
threading.Thread(target=lambda: said.append(far(s["from"], ASK, 90)), daemon=True).start()
n = 0
while time.time() - start < 75:
    n += 1
    t = time.time()
    got.append((round(t - start, 1), visit(n), round(time.time() - t, 2)))
    time.sleep(0.25)
end = time.time() + 40
while not said and time.time() < end:
    time.sleep(1)
after = count()
try:
    was = json.loads(said[0][said[0].index("{"):])
except (IndexError, ValueError):
    was = {}
bad = [(t, c, d) for t, c, d in got if c != 200]
carried = int(after.split()[-1]) - int(before.split()[-1])
print("the main computer was out from second", was.get("left"), "to", was.get("back"))
print("answers:", dict(collections.Counter(c for _, c, _ in got)), "| slowest:", max(d for *_, d in got), "s")
print("not 200:", len(bad), "between seconds", (bad[0][0], bad[-1][0]) if bad else None, bad[:40])
print("visits the second computer carried:", carried)
print("now, main in the tunnel:", main_side()[:1], "| site:", [visit(i) for i in range(5)])
if was.get("left") is None or was.get("back") is None:
    print("RESULT: NOT TESTED, the main computer never left the tunnel" if was.get("left") is None else "RESULT: LOOK NOW, the main computer isn't back in the tunnel")
    sys.exit(1)
print("RESULT:", "the second computer took over" if carried else "FAILED, the second computer carried nothing")
sys.exit(0 if carried else 1)
