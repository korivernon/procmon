"""ahïa ID client: drop this file into any ahiasolutions app (standard library only; copy, don't import across repos).

    from ahia_id_client import verify, change_password, change_pin, Unreachable

    r = verify(username, password, pin)       # pin=None for apps without a PIN
    r.ok          True: the ahïa ID account (r.user = {sub, username, email, name, pin_only})
    r.not_member  True: not an ahïa ID account -> check the app's own account as before
    r.error       why it was refused (wrong / locked / too many tries) -> refuse; don't fall back
    raises Unreachable when the service can't be reached -> check the app's own (last known) hash

On r.ok, the app should: find its own account with that username (never create one unless the app already lets
anyone sign up), store its own hash of the password/PIN just typed (so it still opens offline), copy r.user["email"],
and sign the person in. A password or PIN change in the app's Settings goes through change_password / change_pin
first, then the app updates its own hash.

The superuser (r.user["superuser"], the ahïa ID owner, soccermomkori) is the one exception to "never create": after a
good verify call provision(), which makes or promotes that person's account to the app's highest role (INTEGRATING.md
§3a). Ordinary members never get accounts made for them.

    provision(username, r, find=fn, create_admin=fn, promote=fn) -> (local_username, what)   what: created|promoted|ok|
                                                                                              not_superuser
App-to-app trust (INTEGRATING.md §8): one of your apps calls another as the same person, with no pasted code.
    a = make_assertion(username, audience="helm", scope="claude-code")   # sender: a.ok, a.data["assertion"] (60 s)
    r = redeem_assertion(assertion)    # receiver: r.ok, r.data = {app, audience, scope, user, issued_at, expires_at}
    app_info()                         # {app, requires_pin}: is ahïa ID up and does it know this app's key?
    local_name(central) / central_name(local)   # AHIA_ID_LINKS=<ahïa ID username>:<username here>,...

Settings: AHIA_ID_URL (http://127.0.0.1:1275 on this Mac, https://id.ahiasolutions.com elsewhere) and AHIA_ID_KEY in
the app's .env. With either missing, verify() raises Unreachable, so the app behaves exactly as before.
"""
import json
import os
import urllib.error
import urllib.request

TIMEOUT = 6


class Unreachable(Exception):
    pass


class Result:
    def __init__(self, status: int, body: dict):
        self.status = status
        self.ok = status == 200
        self.user = body.get("user") if self.ok else None
        self.data = body if self.ok else {}
        self.not_member = status == 404
        self.error = None if self.ok or self.not_member else (body.get("error") or f"refused ({status})")

    def __repr__(self):
        return f"<ahia_id {self.status} {self.user or self.error or 'not a member'}>"


def _call(path: str, body: dict | None = None, method: str = "POST") -> Result:
    url, key = os.environ.get("AHIA_ID_URL", "").rstrip("/"), os.environ.get("AHIA_ID_KEY", "")
    if not url or not key:
        raise Unreachable("ahïa ID isn't configured")
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url + path, data=data, method=method, headers={
        "Authorization": "Bearer " + key, "Content-Type": "application/json",
        "User-Agent": "ahia-id-client/1"})            # Cloudflare refuses Python's default agent
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
            return Result(r.status, json.loads(r.read() or b"{}"))
    except urllib.error.HTTPError as e:
        if e.code in (401, 404, 423, 429, 400):
            try:
                payload = json.loads(e.read() or b"{}")
            except ValueError:
                payload = {}
            if e.code == 401 and "registered" in (payload.get("error") or ""):
                raise Unreachable("this app's ahïa ID key was refused") from e
            return Result(e.code, payload)
        raise Unreachable(f"ahïa ID answered {e.code}") from e
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as e:
        raise Unreachable(str(e)) from e


def verify(username: str, password: str, pin: str | None = None) -> Result:
    body = {"username": username, "password": password}
    if pin is not None:
        body["pin"] = pin
    return _call("/v1/verify", body)


def change_password(username: str, current_password: str, new_password: str, pin: str | None = None) -> Result:
    body = {"username": username, "current_password": current_password, "new_password": new_password}
    if pin is not None:
        body["pin"] = pin
    return _call("/v1/password", body)


def change_pin(username: str, password: str, current_pin: str, new_pin: str) -> Result:
    return _call("/v1/pin", {"username": username, "password": password, "current_pin": current_pin,
                             "new_pin": new_pin})


def lookup(username: str) -> Result:
    return _call("/v1/users/" + urllib.request.quote(username), method="GET")


def app_info() -> Result:
    """GET /v1/app -> r.data = {app, requires_pin}. Raises Unreachable when down or the key is refused."""
    return _call("/v1/app", method="GET")


# ----- the superuser (asked 12/09: "soccermomkori should be super user and admin across all ahiasolutions accounts /
# it should create me as an admin/base user with admin permissions whenever i create an account") -----

def ahia_links() -> dict:
    """AHIA_ID_LINKS=<ahïa ID username>:<username here>,... for a member whose account here has another name."""
    out = {}
    for pair in os.environ.get("AHIA_ID_LINKS", "").split(","):
        if ":" in pair:
            central, local = pair.split(":", 1)
            if central.strip() and local.strip():
                out[central.strip().lower()] = local.strip().lower()
    return out


def local_name(central_username: str) -> str:
    """The username here for an ahïa ID username (the same, unless AHIA_ID_LINKS maps it)."""
    c = (central_username or "").strip().lower()
    return ahia_links().get(c, c)


def central_name(local_username: str) -> str:
    """The ahïa ID username for an account here (its own, unless AHIA_ID_LINKS maps one to it)."""
    l = (local_username or "").strip().lower()
    for central, local in ahia_links().items():
        if local == l:
            return central
    return l


def is_superuser(r) -> bool:
    return bool(r is not None and getattr(r, "ok", False) and (r.user or {}).get("superuser"))


def provision(username: str, r, *, find, create_admin, promote) -> tuple:
    """After a good verify(): make sure the superuser has an account here with the app's highest role.

    username       what was typed at sign-in (an ahïa ID username)
    r              the verify() Result
    find(local)          -> the app's account for that username (case-insensitive) or None
    create_admin(local, user) -> make it: active/approved, the app's top role (owner/admin/superuser), the app's own
                                hash of the password just typed; `user` is r.user (email, name)
    promote(account, user)    -> make sure an existing account is active with that top role (no-op if it already is)
    Returns (local_username, what): what is "created", "promoted" (promote ran), or "not_superuser" (nothing done:
    ordinary members never get an account made for them; keep the app's normal "no account here" refusal).
    """
    local = local_name((r.user or {}).get("username") or username) if r is not None and r.ok else local_name(username)
    if not is_superuser(r):
        return local, "not_superuser"
    acct = find(local)
    if acct is None:
        create_admin(local, r.user)
        return local, "created"
    promote(acct, r.user)
    return local, "promoted"


# ----- app-to-app trust (INTEGRATING.md §8) -----

def make_assertion(username: str, audience: str, scope: str) -> Result:
    """For a person signed in to THIS app (their ahïa ID username): a one-minute, one-use assertion `audience` can
    redeem to learn who it is and for what scope. r.data = {assertion, expires_in}."""
    return _call("/v1/assert", {"username": username, "audience": audience, "scope": scope})


def redeem_assertion(assertion: str) -> Result:
    """The receiving app: who sent it and for whom. r.ok with r.data = {app, audience, scope, user, issued_at,
    expires_at}; r.error when it's expired, used, or made for another app. Map r.data["user"]["username"] with
    local_name(), grant only what that scope means in this app, list the grant, and log the use."""
    return _call("/v1/assert/redeem", {"assertion": assertion})
