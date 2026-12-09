"""procmon sign-in through ahïa ID, with the client mocked (never the real service).
Run from ~/Development: /opt/homebrew/bin/python3 -m procmon.tests.ahia_login_check"""
from procmon import app as A
from procmon import ahia_id_client as C

A.app.config["TESTING"] = True
A.check_password = lambda p: p == "local-pw"
A.ahia_models.refresh_in_background = lambda: None      # signing in checks the ahïa models link: never for real here


class R:
    def __init__(self, status, user=None, error=None):
        self.ok, self.not_member = status == 200, status == 404
        self.user = user
        self.error = None if self.ok or self.not_member else error


def post(verify, **form):
    C.verify = verify
    with A.app.test_client() as c:
        r = c.post("/login", data=form)
        with c.session_transaction() as s:
            return r.status_code, bool(s.get("authenticated")), r.get_data(as_text=True)


def raise_unreachable(*a):
    raise C.Unreachable("down")


owner = lambda *a: R(200, {"username": "o", "superuser": True})
member = lambda *a: R(200, {"username": "m", "superuser": False})
refused = lambda *a: R(401, error="Wrong password or PIN.")
not_member = lambda *a: R(404)

assert post(owner, username="o", password="x", pin="1")[:2] == (302, True)
code, ok, body = post(member, username="m", password="x", pin="1"); assert (code, ok) == (401, False) and "owner only" in body
code, ok, body = post(refused, username="o", password="local-pw", pin="1"); assert not ok and "Wrong password" in body  # no fallback
assert not post(not_member, username="z", password="local-pw")[1]
assert post(raise_unreachable, username="o", password="local-pw")[1]          # ahïa ID down: procmon password
assert not post(raise_unreachable, username="o", password="nope")[1]
assert post(lambda *a: R(200, {"username": "soccermomkori"}), username="soccermomkori", password="x", pin="1")[1]  # older ahïa ID: no flag
print("ahia login: all checks passed")
