"""What's asked for on the command line (standby.asked): updating a linked computer's procmon. Nothing real is reached.
    cd ~/Development && python3.11 -m procmon.tests.asked_check"""
import sys
import tempfile
from pathlib import Path

from procmon import link, move, standby

move.DIR = Path(tempfile.mkdtemp())
link.linked_names = lambda: ["one"]
updated, bad = [], 0


def ready(side):
    if fail:
        raise move.Stop("isn't answering yet")
    updated.append(side.name)


def check(what, ok):
    global bad
    bad += not ok
    print("ok  " if ok else "BAD ", what)


def ask(name):
    standby.main([name, "update-node"])
    standby.asked()
    return move._read(move.DIR / "asked-standby" / "last.txt")


move.ready, fail = ready, False
got = ask("one")
check("a linked computer is updated once", updated == ["one"] and got["project"] == "one" and "is this version" in got["said"])
standby.asked()
check("a request is used only once", updated == ["one"])
check("another computer is refused", "isn't a linked" in ask("two")["said"] and updated == ["one"])
fail = True
check("a failure is said", "isn't answering yet" in ask("one")["said"])
sys.exit(1 if bad else 0)
