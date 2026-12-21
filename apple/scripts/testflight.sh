#!/bin/zsh
# Builds the procmon iPhone / iPad app and uploads it to TestFlight, same as pomtrader's and Grounds'
# (apple/scripts/testflight.sh there): install each build from the TestFlight app over any network.
#
# Signs with the App Store Connect API key in ~/.pomtrader/asc.env (ASC_KEY_PATH / ASC_KEY_ID / ASC_ISSUER_ID), so no
# Xcode sign-in is needed. The build number is the time (yyyymmddHHMM), so every upload is newer than the last.
#   apple/scripts/testflight.sh            build + upload (needs the app record in App Store Connect)
#   apple/scripts/testflight.sh --archive  build + sign only (no upload)
set -euo pipefail
cd "$(dirname "$0")/.."
source ~/.pomtrader/asc.env
[[ -f "$ASC_KEY_PATH" && -n "${ASC_KEY_ID:-}" && -n "${ASC_ISSUER_ID:-}" ]] || { echo "~/.pomtrader/asc.env is missing ASC_KEY_PATH / ASC_KEY_ID / ASC_ISSUER_ID"; exit 1; }
AUTH=(-allowProvisioningUpdates -authenticationKeyPath "$ASC_KEY_PATH" -authenticationKeyID "$ASC_KEY_ID" -authenticationKeyIssuerID "$ASC_ISSUER_ID")
BUILD=$(date +%Y%m%d%H%M)
OUT=${TMPDIR:-/tmp}/procmon-testflight-$BUILD
mkdir -p "$OUT"
echo "building $BUILD -> $OUT"
xcodebuild -project Procmon.xcodeproj -scheme Procmon -configuration Release -destination 'generic/platform=iOS' \
  -archivePath "$OUT/Procmon.xcarchive" CURRENT_PROJECT_VERSION=$BUILD "${AUTH[@]}" archive | tail -5
[[ "${1:-}" == "--archive" ]] && { echo "archived (not uploaded): $OUT/Procmon.xcarchive"; exit 0; }
xcodebuild -exportArchive -archivePath "$OUT/Procmon.xcarchive" -exportOptionsPlist scripts/ExportOptions-TestFlight.plist \
  -exportPath "$OUT/export" "${AUTH[@]}" | tail -5
echo "uploaded build $BUILD -- it shows in TestFlight once Apple finishes processing (usually 5-15 minutes)"
