#!/usr/bin/python3
# ----------------------------------------------------------------------------
# Module     : procmon/db.py
# Last updated: 2026-08-21 02:15 EDT
# Description: DB setup for the process monitor. Uses the SAME Postgres
#              instance pomtrader already runs against, but a SEPARATE
#              schema ("procmon", not "pomtrader") -- this is deliberately
#              a standalone tool, not part of pomtrader itself, per the
#              explicit request, while still reusing existing
#              infrastructure rather than standing up a second database.
#
#              PROCMON_DATABASE_URL defaults to the same connection
#              details documented for pomtrader's own Postgres instance
#              this session (admin@127.0.0.1:5433/postgres) -- override
#              via env var if that's not actually right; this default is
#              a reasonable guess grounded in what's been confirmed
#              elsewhere this session, not something verified against a
#              real connection from here.
# ----------------------------------------------------------------------------

from __future__ import annotations

import os
import re
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import sessionmaker



def _from_env_file():
    """The address in procmon's own .env. Scripts that only borrow this module (the nightly restart, release scripts) don't load that
    file, and went to the default below: since 1/1/2027 that's the old database, where nobody would see what they wrote."""
    try:
        text_ = (Path(__file__).resolve().parent / ".env").read_text()
    except OSError:
        return None
    found = re.search(r"""(?m)^\s*(?:export\s+)?PROCMON_DATABASE_URL\s*=\s*["']?([^\s"'#]+)""", text_)
    return found and found[1]


DATABASE_URL = os.environ.get("PROCMON_DATABASE_URL") or _from_env_file() or "postgresql+psycopg2://admin@127.0.0.1:5433/postgres"
# procmon itself follows the machine's database host/port (PROCMON_DB_HOST / PROCMON_DB_PORT), like every process
# it starts.
from procmon import machine as _machine  # noqa: E402
if _machine.db_target():
    DATABASE_URL = _machine.rewrite_url(DATABASE_URL, *_machine.db_target())

_engine = create_engine(DATABASE_URL, pool_pre_ping=True)
_SessionLocal = sessionmaker(bind=_engine, expire_on_commit=False)


def init_db():
    """Creates the procmon schema and all tables if they don't already
    exist. Safe to call on every app startup -- idempotent.

    create_all() only creates missing TABLES, not missing columns on a
    table that already exists -- so a new column added to models.py
    after this schema was first created (e.g. awaiting_restart_
    confirmation) needs its own explicit, idempotent ALTER TABLE here as
    well. Not a real migration tool, just enough to keep an
    already-populated table in sync with models.py without a manual
    psql step."""
    with _engine.connect() as conn:
        conn.execute(text("CREATE SCHEMA IF NOT EXISTS procmon"))
        conn.commit()
    from procmon.models import Base
    Base.metadata.create_all(_engine)
    with _engine.connect() as conn:
        conn.execute(text(
            "ALTER TABLE procmon.processes "
            "ADD COLUMN IF NOT EXISTS awaiting_restart_confirmation BOOLEAN DEFAULT FALSE"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.processes "
            "ADD COLUMN IF NOT EXISTS db_tables JSONB DEFAULT '[]'::jsonb"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.projects ADD COLUMN IF NOT EXISTS public_url TEXT"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.processes ADD COLUMN IF NOT EXISTS live_only BOOLEAN NOT NULL DEFAULT FALSE"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.processes ADD COLUMN IF NOT EXISTS only_platform VARCHAR"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.processes ADD COLUMN IF NOT EXISTS moved_to VARCHAR"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.ai_calls ADD COLUMN IF NOT EXISTS requested_model VARCHAR"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.ai_calls ADD COLUMN IF NOT EXISTS latency_ms INTEGER"
        ))
        conn.execute(text(
            "ALTER TABLE procmon.ai_calls ADD COLUMN IF NOT EXISTS key_hint VARCHAR"
        ))
        conn.commit()


@contextmanager
def get_session():
    session = _SessionLocal()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
