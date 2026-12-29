"""procmon runs as `python -m procmon.app`, and its modules then import procmon.app, which loads app.py a second time. That has to work:
on 12/29 a new blueprint refused to be set up twice, and every page and VSERVER's link broke while all the other checks passed.
    cd ~/Development && python3.11 -m procmon.tests.runs_as_main_check
"""
import sys
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

spec = spec_from_file_location("procmon_as_main", Path(__file__).resolve().parents[1] / "app.py")
main = sys.modules["procmon_as_main"] = module_from_spec(spec)
spec.loader.exec_module(main)                          # what __main__ is: the first load
from procmon import app as second, link  # noqa: E402

assert second.app is not main.app
for a in (main.app, second.app):
    c = a.test_client()
    assert c.get("/login").status_code in (200, 302)
    with c.session_transaction() as s:
        s["authenticated"] = True
    assert c.get("/api/move/none").status_code == 404 and c.get("/").status_code == 200
with main.app.app_context():
    assert link._local_status()["projects"]
print("ok")
