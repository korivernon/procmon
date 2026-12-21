#!/usr/bin/env python3
"""Small App Store Connect helper for procmon's iPhone app (copied from ahïa ID's), using the API key in ~/.pomtrader/asc.env (the same key
testflight.sh signs with). Prints nothing secret.

    asc.py status                 is there an app record for com.ahiasolutions.procmon, and its latest builds
    asc.py testers                make sure an internal TestFlight group "Me" exists for it with the account holder
    asc.py register               register the app's and the widgets' bundle ids (Push, App Groups), so App Store Connect's New App
                                  form offers it; re-running adds any capability that is missing
"""
import json
import os
import pathlib
import sys
import time
import urllib.error
import urllib.request

import jwt

BUNDLE = "com.ahiasolutions.procmon"
BUNDLES = {BUNDLE: ("procmon", ["PUSH_NOTIFICATIONS", "APP_GROUPS"]),
           BUNDLE + ".widgets": ("procmon widgets", ["APP_GROUPS"])}
API = "https://api.appstoreconnect.apple.com/v1"


def env() -> dict:
    out = {}
    for line in pathlib.Path("~/.pomtrader/asc.env").expanduser().read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k.strip().removeprefix("export ").strip()] = os.path.expandvars(os.path.expanduser(v.strip().strip('"\'')))
    return out


def token() -> str:
    e = env()
    key = pathlib.Path(e["ASC_KEY_PATH"]).read_text()
    now = int(time.time())
    return jwt.encode({"iss": e["ASC_ISSUER_ID"], "iat": now, "exp": now + 1200, "aud": "appstoreconnect-v1"}, key,
                      algorithm="ES256", headers={"kid": e["ASC_KEY_ID"], "typ": "JWT"})


def call(method: str, path: str, body: dict | None = None) -> dict:
    req = urllib.request.Request(API + path, method=method, data=json.dumps(body).encode() if body else None,
                                 headers={"Authorization": f"Bearer {token()}", "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            text = r.read().decode()
            return json.loads(text) if text else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode()[:600]
        raise SystemExit(f"{method} {path}: HTTP {exc.code} {detail}") from None


def app() -> dict | None:
    data = call("GET", f"/apps?filter[bundleId]={BUNDLE}").get("data") or []
    return data[0] if data else None


def main() -> None:
    what = sys.argv[1] if len(sys.argv) > 1 else "status"
    if what == "register":
        for ident, (name, caps) in BUNDLES.items():
            found = call("GET", f"/bundleIds?filter[identifier]={ident}").get("data") or []
            exact = [b for b in found if b["attributes"].get("identifier") == ident]
            if exact:
                bid = exact[0]
                print(f"bundle id {ident} is already registered ({bid['attributes'].get('name')})")
            else:
                bid = call("POST", "/bundleIds", {"data": {"type": "bundleIds", "attributes": {
                    "identifier": ident, "name": name, "platform": "UNIVERSAL"}}})["data"]
                print(f"registered {ident} as {name}")
            have = {c["attributes"].get("capabilityType") for c in
                    call("GET", f"/bundleIds/{bid['id']}/bundleIdCapabilities").get("data") or []}
            for cap in caps:
                if cap in have:
                    print(f"  {cap}: on")
                    continue
                call("POST", "/bundleIdCapabilities", {"data": {"type": "bundleIdCapabilities",
                    "attributes": {"capabilityType": cap},
                    "relationships": {"bundleId": {"data": {"type": "bundleIds", "id": bid["id"]}}}}})
                print(f"  {cap}: turned on")
        return
    a = app()
    if not a:
        print(f"no app record for {BUNDLE} yet")
        return
    print(f"app {a['id']}: {a['attributes'].get('name')} ({BUNDLE})")
    if what == "status":
        builds = call("GET", f"/builds?filter[app]={a['id']}&sort=-uploadedDate&limit=3").get("data") or []
        for b in builds:
            at = b["attributes"]
            print(f"  build {at.get('version')}: {at.get('processingState')} uploaded {at.get('uploadedDate')}")
        if not builds:
            print("  no builds uploaded yet")
    elif what == "testers":
        groups = call("GET", f"/apps/{a['id']}/betaGroups").get("data") or []
        me = next((g for g in groups if g["attributes"].get("name") == "Me"), None)
        if not me:
            me = call("POST", "/betaGroups", {"data": {"type": "betaGroups", "attributes": {
                "name": "Me", "isInternalGroup": True, "hasAccessToAllBuilds": True},
                "relationships": {"app": {"data": {"type": "apps", "id": a["id"]}}}}})["data"]
            print("made the internal group Me")
        users = call("GET", "/users?limit=20").get("data") or []
        holder = next((u for u in users if "ACCOUNT_HOLDER" in (u["attributes"].get("roles") or [])), users[0] if users else None)
        if not holder:
            print("no App Store Connect user found to add")
            return
        testers = call("GET", f"/betaGroups/{me['id']}/betaTesters").get("data") or []
        email = holder["attributes"].get("username")
        if any(t["attributes"].get("email") == email for t in testers):
            print("the account holder is already a tester in Me")
            return
        call("POST", "/betaTesters", {"data": {"type": "betaTesters", "attributes": {
            "email": email, "firstName": holder["attributes"].get("firstName") or "",
            "lastName": holder["attributes"].get("lastName") or ""},
            "relationships": {"betaGroups": {"data": [{"type": "betaGroups", "id": me["id"]}]}}}})
        print("added the account holder to Me")


if __name__ == "__main__":
    main()
