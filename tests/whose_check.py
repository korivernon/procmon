"""Which database tables are a project's own and which it borrows (move.whose). Reads nothing real.
    cd ~/Development && python3.11 -m procmon.tests.whose_check"""
import sys

from procmon.move import whose

T = {"spotter": {"users"}, "ahia_id": {"accounts"}, "everything": {"events"}, "pomtrader": {"notification_settings", "orders"},
     "coffee_chats": {"meetings"}, "blackbook": {"people"}, "records_a": {"notes"}, "records_b": {"notes"}}
P = ["spotter", "ahia-id", "forall", "pomtrader", "coffee-chats", "blackbook", "equitize", "clinic"]
bad = 0


def check(what, got, want):
    global bad
    bad += got != want
    print("ok  " if got == want else "BAD ", what, "" if got == want else got)


def ask(project, text, env=None):
    return whose(project, project, text, env or {}, T, P)


check("names in quotes aren't tables (Spotter, 12/31)", ask("spotter", 'x = {"ahia_id": 1}; f(scope="everything")', {"SPOTTER_DB_SCHEMA": "spotter"}), (["spotter"], {}))
check("a default for its schema setting counts", ask("forall", 'os.environ.get("EV_DB_SCHEMA", "everything")\nBOOK_SCHEMA = "blackbook"'), (["everything"], {"blackbook": []}))
check("the set with the project's name is its own", ask("coffee-chats", 'SCHEMA = "coffee_chats"\nq("SELECT 1 FROM pomtrader.notification_settings")'),
      (["coffee_chats"], {"pomtrader": ["notification_settings"]}))
check("one borrowed table doesn't make the whole set its own", ask("clinic", "SELECT * FROM pomtrader.notification_settings"), ([], {"pomtrader": ["notification_settings"]}))
check("another project's set is never its own", ask("equitize", 'SCHEMA = "pomtrader"'), ([], {"pomtrader": []}))
check("search_path in its address counts", ask("clinic", "", {"DB": "postgresql://h/d?options=-csearch_path%3Dblackbook"})[0], [])
check("a dotted word that is no table is ignored", ask("spotter", 'SCHEMA = "spotter"\nfrom everything.views import x'), (["spotter"], {}))
check("two sets of its own are both said", ask("clinic", "CREATE SCHEMA IF NOT EXISTS records_a; CREATE SCHEMA records_b"), (["records_a", "records_b"], {}))
sys.exit(1 if bad else 0)
