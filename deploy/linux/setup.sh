#!/usr/bin/env bash
# ----------------------------------------------------------------------------
# procmon/deploy/linux/setup.sh
# Sets up an Ubuntu/Debian machine to run procmon and the projects it controls, for the signed-in user. Nothing here
# uses sudo: without the postgresql package, Postgres's own packages are downloaded and unpacked in the data folder;
# if python3-venv is missing it prints the one apt line to run and stops (exit 3). Asked 11/27: "can you please set up a procmon for this linux box".
#
#   Postgres   its own cluster in ~/.local/share/procmon-node/pgdata, user admin, 127.0.0.1:<port> only (default
#              5433, like the Mac); the binaries come from the postgresql package
#   procmon    ~/Servers/procmon with its own venv, listening on 127.0.0.1:8600 only
#   at boot    systemd user units procmon-pg + procmon-node, with lingering on so they start before anyone signs in
#              (Helm's installer turns lingering on already; without it they start at sign-in)
#
# Re-running is safe: every step checks first, and procmon's .env (its password) is never replaced. Usage:
#   bash setup.sh [bundle.zip]
# The bundle (made on the Mac by deploy/make_bundle.py) holds procmon, any projects being moved and their schemas.
# Settings (environment): PROCMON_ROOT (~/Servers), PROCMON_PG_PORT (5433), PROCMON_PORT (8600).
# ----------------------------------------------------------------------------
set -euo pipefail

BUNDLE="${1:-}"
ROOT="${PROCMON_ROOT:-$HOME/Servers}"
PGPORT="${PROCMON_PG_PORT:-5433}"
PORT="${PROCMON_PORT:-8600}"
BASE="${XDG_DATA_HOME:-$HOME/.local/share}/procmon-node"
PGDATA="$BASE/pgdata"
UNITS="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
step() { echo "== $*"; }

# ---- what the system needs ----------------------------------------------------------------------------------------
mkdir -p "$BASE/run" "$BASE/logs" "$ROOT" "$UNITS"
chmod 700 "$BASE"
# Postgres: the system's when the postgresql package is installed; otherwise its packages are downloaded (apt-get
# download needs no sudo) and unpacked into $BASE/pg, so nothing waits on someone typing the password.
PGBIN="$(ls -d /usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1 || true)"
PGLIB=""
if [ -z "$PGBIN" ] || [ ! -x "$PGBIN/initdb" ]; then
  PGBIN="$(ls -d "$BASE"/pg/usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1 || true)"
  if [ -z "$PGBIN" ] && command -v apt-get >/dev/null; then
    step "Downloading Postgres into $BASE/pg (no sudo)"
    major="$(apt-cache search --names-only '^postgresql-[0-9]+$' 2>/dev/null | sed -E 's/^postgresql-([0-9]+).*/\1/' | sort -n | tail -1)"
    dl="$(mktemp -d)"
    (cd "$dl" && apt-get download -q "postgresql-$major" "postgresql-client-$major" libpq5 >/dev/null)
    for deb in "$dl"/*.deb; do dpkg-deb -x "$deb" "$BASE/pg"; done
    rm -rf "$dl"
    PGBIN="$(ls -d "$BASE"/pg/usr/lib/postgresql/*/bin 2>/dev/null | sort -V | tail -1 || true)"
  fi
  PGLIB="$(ls -d "$BASE"/pg/usr/lib/*-linux-gnu 2>/dev/null | head -1 || true)"
  [ -n "$PGLIB" ] && export LD_LIBRARY_PATH="$PGLIB${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
fi
missing=()
python3 -c 'import venv' 2>/dev/null && python3 -m venv --help >/dev/null 2>&1 || missing+=(python3-venv)
[ -n "$PGBIN" ] && [ -x "$PGBIN/initdb" ] || missing+=(postgresql)
if [ ${#missing[@]} -gt 0 ]; then
  echo "NEEDS: sudo apt-get install -y ${missing[*]}"
  exit 3
fi
ENVLINE=""
[ -n "$PGLIB" ] && ENVLINE="Environment=LD_LIBRARY_PATH=$PGLIB"

# ---- Postgres: a cluster of our own -----------------------------------------------------------------------------------
if [ ! -f "$PGDATA/PG_VERSION" ]; then
  step "Creating the database cluster (user admin, 127.0.0.1:$PGPORT only)"
  "$PGBIN/initdb" -D "$PGDATA" -U admin -A trust -E UTF8 --locale=C >/dev/null
  # The package's socket folder (/var/run/postgresql) belongs to the postgres user, so ours lives in $BASE/run.
  printf "\nlisten_addresses = 'localhost'\nport = %s\nmax_connections = 60\njit = off\nunix_socket_directories = '%s'\n" \
    "$PGPORT" "$BASE/run" >> "$PGDATA/postgresql.conf"
fi

# ---- the bundle: procmon + projects + their data ----------------------------------------------------------------------
if [ -n "$BUNDLE" ]; then
  step "Unpacking the bundle"
  stage="$(mktemp -d)"
  python3 -I -m zipfile -e "$BUNDLE" "$stage"
  for dir in "$stage"/projects/*/; do
    name="$(basename "$dir")"
    mkdir -p "$ROOT/$name"
    # Code is replaced; .env, .venv, venv and data/ already on this machine are kept.
    (cd "$dir" && tar -cf - --exclude=./.env --exclude=./.venv --exclude=./venv .) | (cd "$ROOT/$name" && tar -xf -)
  done
  SCHEMAS=()
  for sql in "$stage"/db/*.sql; do [ -e "$sql" ] && SCHEMAS+=("$sql"); done
fi
[ -f "$ROOT/procmon/app.py" ] || { echo "procmon is not in $ROOT/procmon: pass the bundle"; exit 2; }

# ---- procmon's venv and settings --------------------------------------------------------------------------------------
if [ ! -x "$ROOT/procmon/.venv/bin/python" ]; then
  step "Making procmon's venv"
  python3 -m venv "$ROOT/procmon/.venv"
fi
"$ROOT/procmon/.venv/bin/python" -m pip install -q --disable-pip-version-check -r "$ROOT/procmon/requirements.txt"

ENVF="$ROOT/procmon/.env"
if [ ! -f "$ENVF" ]; then
  step "Writing procmon's settings (a new random password: grep PROCMON_PASSWORD $ENVF)"
  rnd() { python3 -c 'import secrets; print(secrets.token_urlsafe(24))'; }
  umask 077
  cat > "$ENVF" <<EOF
PROCMON_PASSWORD=$(rnd)
FLASK_SECRET_KEY=$(rnd)
PROCMON_DATABASE_URL=postgresql+psycopg2://admin@127.0.0.1:$PGPORT/postgres
PROCMON_PORT=$PORT
PROCMON_HOST=127.0.0.1
PROCMON_BASE_URL=http://127.0.0.1:$PORT
PROCMON_MACHINE=$(hostname -s)
PROCMON_ROLE=standby
PROCMON_PROJECTS_ROOT=$ROOT
PROCMON_PYTHON=/usr/bin/python3
PROCMON_LOG_DIR=$BASE/logs
EOF
  umask 022
fi
chmod 600 "$ENVF"

# ---- systemd user units -----------------------------------------------------------------------------------------------
cat > "$UNITS/procmon-pg.service" <<EOF
[Unit]
Description=Postgres for procmon (127.0.0.1:$PGPORT)

[Service]
$ENVLINE
ExecStart=$PGBIN/postgres -D $PGDATA
ExecReload=/bin/kill -HUP \$MAINPID
KillSignal=SIGINT
KillMode=mixed
TimeoutStopSec=60
Restart=on-failure
RestartSec=5

[Install]
WantedBy=default.target
EOF
cat > "$UNITS/procmon-node.service" <<EOF
[Unit]
Description=procmon (127.0.0.1:$PORT)
Requires=procmon-pg.service
After=procmon-pg.service network-online.target

[Service]
$ENVLINE
WorkingDirectory=$ROOT
# pg_isready answers at once (its -t is a connect timeout, not a wait), so ask until Postgres is up
ExecStartPre=/bin/sh -c 'for i in \$(seq 60); do $PGBIN/pg_isready -q -h 127.0.0.1 -p $PGPORT && exit 0; sleep 1; done; exit 1'
ExecStart=$ROOT/procmon/.venv/bin/python -m procmon.app
Environment=PYTHONUNBUFFERED=1
# Only procmon itself is stopped with the unit: the apps it started keep running and are adopted when it comes back,
# as on the Mac.
KillMode=process
Restart=always
RestartSec=5
StandardOutput=append:$BASE/logs/procmon.out.log
StandardError=append:$BASE/logs/procmon.out.log

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
systemctl --user enable --now procmon-pg.service >/dev/null 2>&1
for _ in $(seq 60); do "$PGBIN/pg_isready" -q -h 127.0.0.1 -p "$PGPORT" && break; sleep 1; done
"$PGBIN/pg_isready" -q -h 127.0.0.1 -p "$PGPORT" || { echo "Postgres did not start: journalctl --user -u procmon-pg"; exit 1; }
step "Postgres: $("$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U admin -d postgres -Atc 'show server_version')"

for sql in "${SCHEMAS[@]:-}"; do
  [ -n "$sql" ] || continue
  schema="$(basename "$sql" .sql)"
  if [ "$("$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U admin -d postgres -Atc "select 1 from pg_namespace where nspname='$schema'")" = 1 ]; then
    step "Schema $schema already here: left as it is"; continue
  fi
  step "Loading schema $schema"
  "$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U admin -d postgres -v ON_ERROR_STOP=1 -q -f "$sql" >/dev/null
done
[ -n "$BUNDLE" ] && rm -rf "$stage"

systemctl --user enable procmon-node.service >/dev/null 2>&1
systemctl --user restart procmon-node.service
if [ "$(loginctl show-user "$USER" -p Linger --value 2>/dev/null)" != yes ]; then
  loginctl enable-linger "$USER" 2>/dev/null || sudo -n loginctl enable-linger "$USER" 2>/dev/null \
    || echo "NOTE: to start at boot before sign-in, run once: sudo loginctl enable-linger $USER"
fi
for _ in $(seq 30); do
  python3 -c "import urllib.request,sys; urllib.request.urlopen('http://127.0.0.1:$PORT/login', timeout=2)" 2>/dev/null && break
  sleep 1
done
if systemctl --user is-active -q procmon-node.service; then
  step "procmon is running: http://127.0.0.1:$PORT (log: $BASE/logs/procmon.out.log)"
else
  echo "procmon did not stay up: tail $BASE/logs/procmon.out.log"; exit 1
fi
