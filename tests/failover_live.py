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


before = count()
sides = {n: x["ok"] for n, x in s["hot"].get("sides", {}).items()}
fine = s["hot"].get("status") == "on" and len(sides) == 2 and all(sides.values()) and before.startswith("True") and [visit(i) for i in range(5)] == [200] * 5
print("both:", sides, "| second in the tunnel, visits so far:", before, "| ready:", fine)
if not fine or not go:
    sys.exit(0 if fine else 1)

# Only the shared tunnel's connector: every other cloudflared there is noted first and left alone. Ends by itself after 30 s, and
# procmon's program there puts it back.
DROP = f'''$f = "$env:USERPROFILE\\.config\\procmon\\moves\\hot\\{project}.status"
$c = (Get-Content $f | ConvertFrom-Json).connector[0]
$leave = @(Get-Process cloudflared | Where-Object {{ $_.Id -ne $c }} | ForEach-Object Id)
$end = (Get-Date).AddSeconds(30); $n = 0
while ((Get-Date) -lt $end) {{ Get-Process cloudflared -ErrorAction SilentlyContinue | Where-Object {{ $leave -notcontains $_.Id }} | ForEach-Object {{ Stop-Process -Id $_.Id -Force; $n++ }}; Start-Sleep -Milliseconds 300 }}
"dropped $n, left alone $($leave.Count)"'''
said, start, got = [], time.time(), []
threading.Thread(target=lambda: said.append(far(s["from"], DROP, 60)), daemon=True).start()
n = 0
while time.time() - start < 75:
    n += 1
    t = time.time()
    got.append((round(t - start), visit(n), round(time.time() - t, 2)))
    time.sleep(0.25)
print(said)
print("answers:", dict(collections.Counter(c for _, c, _ in got)))
print("not 200 at second:", [(t, c, d) for t, c, d in got if c != 200])
print("slowest:", max(d for *_, d in got), "s")
print("second computer, visits after:", count())
end = time.time() + 90
while time.time() < end:
    now = far(s["from"], f'(Get-Content "$env:USERPROFILE\\.config\\procmon\\moves\\hot\\{project}.status" | ConvertFrom-Json).in')
    if now == "True":
        break
    time.sleep(5)
print("main computer back in the tunnel:", now, "| site:", [visit(i) for i in range(5)])
