#!/usr/bin/env bash
# ----------------------------------------------------------------------------
# procmon/deploy/mac/setup.sh
# Sets up a Mac (not the hub) to run procmon for the signed-in user, nothing as root. Asked 12/25: procmon "as a
# standalone application that i can have on all my machines". Normally run by install.sh, which the hub's dashboard
# hands out (Add a machine); by hand: bash setup.sh bundle.zip
#
#   Python     Homebrew's python3.11+ (or the system's if it is 3.10+), in a venv of procmon's own
#   Postgres   its own cluster in ~/Library/Application Support/procmon-node/pgdata, user admin, 127.0.0.1 only, from
#              Homebrew's postgresql (installed with brew when missing) or Postgres.app
#   procmon    ~/Servers/procmon, listening on 127.0.0.1:8600 only
#   at login   LaunchAgents com.ahiasolutions.procmon-pg and com.ahiasolutions.procmon-node (KeepAlive; ProcessType
#              Interactive, or macOS runs procmon and its apps at background priority)
#   launcher   ~/Applications/procmon.app opens the hub's dashboard at this Mac
#
# Re-running upgrades in place: code is replaced; .env, the venv and the database are kept.
# Settings (environment): PROCMON_ROOT (~/Servers), PROCMON_PG_PORT (5433), PROCMON_PORT (8600).
# ----------------------------------------------------------------------------
set -euo pipefail

BUNDLE="${1:-}"
ROOT="${PROCMON_ROOT:-$HOME/Servers}"
PGPORT="${PROCMON_PG_PORT:-5433}"
PORT="${PROCMON_PORT:-8600}"
BASE="$HOME/Library/Application Support/procmon-node"
PGDATA="$BASE/pgdata"
LOGS="$HOME/Library/Logs/procmon-node"
AGENTS="$HOME/Library/LaunchAgents"
UIDN="$(id -u)"
step() { echo "== $*"; }

if launchctl print "gui/$UIDN/com.trapbookpro.procmon" >/dev/null 2>&1; then
  echo "This Mac runs the hub procmon (com.trapbookpro.procmon): nothing to install here."; exit 1
fi
mkdir -p "$BASE/run" "$LOGS" "$ROOT" "$AGENTS"
chmod 700 "$BASE"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

# ---- Python ---------------------------------------------------------------------------------------------------------
PY=""
for c in python3.13 python3.12 python3.11 python3; do
  p="$(command -v "$c" || true)"
  if [ -n "$p" ] && "$p" -c 'import sys, venv; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then PY="$p"; break; fi
done
if [ -z "$PY" ]; then
  command -v brew >/dev/null || { echo "NEEDS: Python 3.10+ (install Homebrew, then: brew install python@3.12)"; exit 3; }
  step "Installing Python with Homebrew"; brew install -q python@3.12; PY="$(brew --prefix)/bin/python3.12"
fi
step "Python: $("$PY" --version)"

# ---- Postgres -------------------------------------------------------------------------------------------------------
PGBIN=""
for d in $(ls -d /opt/homebrew/opt/postgresql@*/bin /usr/local/opt/postgresql@*/bin 2>/dev/null | sort -V -r) \
         /Applications/Postgres.app/Contents/Versions/latest/bin; do
  [ -x "$d/initdb" ] && { PGBIN="$d"; break; }
done
if [ -z "$PGBIN" ]; then
  command -v brew >/dev/null || { echo "NEEDS: Postgres (Homebrew's postgresql@16 or Postgres.app)"; exit 3; }
  step "Installing Postgres 16 with Homebrew"; brew install -q postgresql@16
  PGBIN="$(brew --prefix)/opt/postgresql@16/bin"
fi
if [ ! -f "$PGDATA/PG_VERSION" ]; then
  if "$PGBIN/pg_isready" -q -h 127.0.0.1 -p "$PGPORT"; then
    echo "Port $PGPORT is taken by another Postgres: set PROCMON_PG_PORT to a free one"; exit 2
  fi
  step "Creating the database cluster (user admin, 127.0.0.1:$PGPORT only)"
  "$PGBIN/initdb" -D "$PGDATA" -U admin -A trust -E UTF8 --locale=C >/dev/null
  printf "\nlisten_addresses = 'localhost'\nport = %s\nmax_connections = 60\nunix_socket_directories = '%s'\n" \
    "$PGPORT" "$BASE/run" >> "$PGDATA/postgresql.conf"
fi

# ---- the bundle -----------------------------------------------------------------------------------------------------
if [ -n "$BUNDLE" ]; then
  step "Unpacking procmon"
  stage="$(mktemp -d)"
  "$PY" -I -m zipfile -e "$BUNDLE" "$stage"
  for dir in "$stage"/projects/*/; do
    name="$(basename "$dir")"; mkdir -p "$ROOT/$name"
    (cd "$dir" && tar -cf - --exclude=./.env --exclude=./.venv --exclude=./venv .) | (cd "$ROOT/$name" && tar -xf -)
  done
  rm -rf "$stage"
fi
[ -f "$ROOT/procmon/app.py" ] || { echo "procmon is not in $ROOT/procmon: pass the bundle"; exit 2; }

if [ ! -x "$ROOT/procmon/.venv/bin/python" ]; then step "Making procmon's venv"; "$PY" -m venv "$ROOT/procmon/.venv"; fi
"$ROOT/procmon/.venv/bin/python" -m pip install -q --disable-pip-version-check -r "$ROOT/procmon/requirements.txt"

ENVF="$ROOT/procmon/.env"
if [ ! -f "$ENVF" ]; then
  step "Writing procmon's settings"
  rnd() { "$PY" -c 'import secrets; print(secrets.token_urlsafe(24))'; }
  umask 077
  cat > "$ENVF" <<EOF
PROCMON_PASSWORD=$(rnd)
FLASK_SECRET_KEY=$(rnd)
PROCMON_DATABASE_URL=postgresql+psycopg2://admin@127.0.0.1:$PGPORT/postgres
PROCMON_PORT=$PORT
PROCMON_HOST=127.0.0.1
PROCMON_BASE_URL=http://127.0.0.1:$PORT
PROCMON_MACHINE=$(scutil --get LocalHostName 2>/dev/null || hostname -s)
PROCMON_ROLE=standby
PROCMON_PROJECTS_ROOT=$ROOT
PROCMON_PYTHON=$PY
PROCMON_LOG_DIR=$LOGS
EOF
  umask 022
fi
chmod 600 "$ENVF"

# ---- LaunchAgents ---------------------------------------------------------------------------------------------------
cat > "$AGENTS/com.ahiasolutions.procmon-pg.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.ahiasolutions.procmon-pg</string>
  <key>ProgramArguments</key><array><string>$PGBIN/postgres</string><string>-D</string><string>$PGDATA</string></array>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
  <key>StandardOutPath</key><string>$LOGS/postgres.log</string><key>StandardErrorPath</key><string>$LOGS/postgres.log</string>
</dict></plist>
EOF
# Only procmon itself is the job: the apps it starts run in their own sessions and are adopted when it comes back.
cat > "$AGENTS/com.ahiasolutions.procmon-node.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>Label</key><string>com.ahiasolutions.procmon-node</string>
  <key>ProgramArguments</key><array><string>$ROOT/procmon/.venv/bin/python</string><string>-m</string><string>procmon.app</string></array>
  <key>WorkingDirectory</key><string>$ROOT</string>
  <key>EnvironmentVariables</key><dict><key>PYTHONUNBUFFERED</key><string>1</string>
    <key>PATH</key><string>/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin</string></dict>
  <key>RunAtLoad</key><true/><key>KeepAlive</key><true/><key>ThrottleInterval</key><integer>10</integer>
  <key>ProcessType</key><string>Interactive</string><key>AbandonProcessGroup</key><true/>
  <key>StandardOutPath</key><string>$LOGS/procmon.out.log</string><key>StandardErrorPath</key><string>$LOGS/procmon.out.log</string>
</dict></plist>
EOF
for job in procmon-pg; do
  launchctl print "gui/$UIDN/com.ahiasolutions.$job" >/dev/null 2>&1 || launchctl bootstrap "gui/$UIDN" "$AGENTS/com.ahiasolutions.$job.plist"
done
for _ in $(seq 60); do "$PGBIN/pg_isready" -q -h 127.0.0.1 -p "$PGPORT" && break; sleep 1; done
"$PGBIN/pg_isready" -q -h 127.0.0.1 -p "$PGPORT" || { echo "Postgres did not start: $LOGS/postgres.log"; exit 1; }
step "Postgres: $("$PGBIN/psql" -h 127.0.0.1 -p "$PGPORT" -U admin -d postgres -Atc 'show server_version')"
if launchctl print "gui/$UIDN/com.ahiasolutions.procmon-node" >/dev/null 2>&1; then
  launchctl kickstart -k "gui/$UIDN/com.ahiasolutions.procmon-node"
else
  launchctl bootstrap "gui/$UIDN" "$AGENTS/com.ahiasolutions.procmon-node.plist"
fi

# ---- the launcher ---------------------------------------------------------------------------------------------------
APP="$HOME/Applications/procmon.app"
mkdir -p "$APP/Contents/MacOS" "$APP/Contents/Resources"
cat > "$APP/Contents/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
  <key>CFBundleName</key><string>procmon</string><key>CFBundleIdentifier</key><string>com.ahiasolutions.procmon.launcher</string>
  <key>CFBundleExecutable</key><string>procmon</string><key>CFBundleIconFile</key><string>procmon</string>
  <key>CFBundlePackageType</key><string>APPL</string><key>LSUIElement</key><true/>
</dict></plist>
EOF
cat > "$APP/Contents/MacOS/procmon" <<EOF
#!/bin/sh
# The hub's dashboard, at this Mac; this Mac's own procmon when it isn't linked to a hub.
hub=\$(sed -n 's/^PROCMON_HUB_URL=//p' "$ENVF" | tail -1)
if [ -n "\$hub" ]; then open "\$hub/#machines"; else open "http://127.0.0.1:$PORT"; fi
EOF
chmod +x "$APP/Contents/MacOS/procmon"
if [ -f "$ROOT/procmon/static/icon-512.png" ]; then
  sips -s format icns "$ROOT/procmon/static/icon-512.png" --out "$APP/Contents/Resources/procmon.icns" >/dev/null 2>&1 || true
fi
touch "$APP"

for _ in $(seq 40); do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/login" && break; sleep 1
done
if curl -s -o /dev/null "http://127.0.0.1:$PORT/login"; then
  step "procmon is running: http://127.0.0.1:$PORT (log: $LOGS/procmon.out.log); launcher: $APP"
else
  echo "procmon did not come up: tail $LOGS/procmon.out.log"; exit 1
fi
