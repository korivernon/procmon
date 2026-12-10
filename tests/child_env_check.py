"""A child process never inherits procmon's own ahïa keys (12/10: PomTrader and Helm redeemed ahïa ID assertions as
procmon). Run:  cd ~/Development && python3 procmon/tests/child_env_check.py"""
import os, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from procmon import process_manager as pm

with tempfile.TemporaryDirectory() as d:
    path = os.path.join(d, ".env")
    open(path, "w").write("AHIA_ID_KEY=procmons-key\nAHIA_ID_URL=https://id.example\nAHIA_AI_KEY=procmons-ai\n"
                          "OTHER_KEY=shared\n")
    pm._own_env_path = lambda: path
    os.environ.update(AHIA_ID_KEY="procmons-key", AHIA_ID_URL="https://id.example", AHIA_AI_KEY="procmons-ai",
                      OTHER_KEY="shared")
    env = pm._child_base_env()
    assert "AHIA_ID_KEY" not in env and "AHIA_AI_KEY" not in env           # procmon's identity stays home
    assert env["AHIA_ID_URL"] == "https://id.example" and env["OTHER_KEY"] == "shared"   # addresses and the rest pass
    assert pm._child_base_env({"AHIA_ID_KEY": "the-apps-own"})["AHIA_ID_KEY"] == "procmons-key"  # set below by update
    os.environ["AHIA_ID_KEY"] = "exported-in-the-shell"                     # not procmon's .env value: left alone
    assert pm._child_base_env()["AHIA_ID_KEY"] == "exported-in-the-shell"
    pm._own_env_path = lambda: os.path.join(d, "missing.env")
    assert "AHIA_AI_KEY" in pm._child_base_env()                           # no file, nothing to strip
print("child_env_check: ok")
