#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/auth.py
# Last updated: 2026-08-21 02:30 EDT
# Description: Minimal, single-owner session auth. This tool can execute
#              arbitrary shell commands on this machine on request --
#              treat reaching it as equivalent to having a terminal open
#              here, and secure it accordingly. A password check alone is
#              NOT sufficient if this is reachable from the open internet
#              -- see the deployment note in app.py's own module
#              docstring for why a tunnel/VPN in front of this matters
#              at least as much as the password itself.
# ----------------------------------------------------------------------------

from __future__ import annotations

import functools
import hmac
import os

from flask import jsonify, redirect, session, url_for

PROCMON_PASSWORD = os.environ.get("PROCMON_PASSWORD")


def check_password(candidate: str) -> bool:
    if not PROCMON_PASSWORD:
        return False
    # Timing-safe comparison -- a naive == comparison leaks how many
    # leading characters matched via response-time differences, a real
    # (if narrow) attack surface for a tool that can run shell commands.
    return hmac.compare_digest(candidate, PROCMON_PASSWORD)


def login_required(view):
    """A signed-in browser, or procmon's iPhone app with its token (native.py) -- the app reads the same /api/* JSON
    the pages do. A wrong token gets a 401, not the sign-in page, so the app knows to sign in again."""
    @functools.wraps(view)
    def wrapped(*args, **kwargs):
        if session.get("authenticated"):
            return view(*args, **kwargs)
        from procmon import native
        raw = native.bearer()
        if raw:
            if native.token_ok(raw):
                return view(*args, **kwargs)
            return jsonify({"error": "signed out"}), 401
        return redirect(url_for("login"))
    return wrapped
