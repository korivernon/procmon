#!/usr/bin/env bash
# procmon for this Mac or Linux machine, linked to the hub that handed out this script (link.py). Paste the line the
# hub's dashboard shows under "Add a machine"; it carries a one-time code. Re-running upgrades in place.
set -euo pipefail
HUB='__HUB__'
CODE='__CODE__'
ROOT="${PROCMON_ROOT:-$HOME/Servers}"

case "$(uname -s)" in
  Darwin) OS=mac; NAME="$(scutil --get ComputerName 2>/dev/null || hostname -s)" ;;
  Linux)  OS=linux; NAME="$(hostname -s)" ;;
  *) echo "procmon installs on macOS, Linux and Windows (use install.ps1 there)"; exit 1 ;;
esac
NAME="${PROCMON_NODE_NAME:-$NAME}"
case "$(printf %s "$NAME $(hostname)" | tr -cd '[:alnum:]' | tr '[:upper:]' '[:lower:]')" in
  *kvmdprovider*) echo "procmon is never installed on KVMDPROVIDER (it shows patient records)."; exit 1 ;;
esac

echo "== procmon for $NAME, linked to $HUB"
tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT
if command -v curl >/dev/null; then curl -fsSL "$HUB/node-link/bundle?code=$CODE" -o "$tmp/procmon.zip"
else python3 -c 'import sys, urllib.request as u; open(sys.argv[2], "wb").write(u.urlopen(u.Request(sys.argv[1], headers={"User-Agent": "procmon-install"})).read())' \
       "$HUB/node-link/bundle?code=$CODE" "$tmp/procmon.zip"; fi
python3 -I -m zipfile -e "$tmp/procmon.zip" "$tmp/x"
bash "$tmp/x/projects/procmon/deploy/$OS/setup.sh" "$tmp/procmon.zip"

echo "== Linking to the hub"
(cd "$ROOT" && "$ROOT/procmon/.venv/bin/python" -m procmon.link join "$HUB" "$CODE" "$ROOT/procmon/.env" "$NAME")
if [ "$OS" = mac ]; then
  launchctl kickstart -k "gui/$(id -u)/com.ahiasolutions.procmon-node"
else
  systemctl --user restart procmon-node.service
  mkdir -p "$HOME/.local/share/applications"
  cat > "$HOME/.local/share/applications/procmon.desktop" <<EOF
[Desktop Entry]
Type=Application
Name=procmon
Comment=Processes on all your machines
Exec=xdg-open $HUB/#machines
Icon=$ROOT/procmon/static/icon-192.png
Categories=System;Monitor;
EOF
fi
echo "== Done: $NAME shows on $HUB under Other machines within a minute."
