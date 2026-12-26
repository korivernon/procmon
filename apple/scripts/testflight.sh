#!/bin/zsh
# Builds the procmon iPhone / iPad app and uploads it to TestFlight, same as pomtrader's and Grounds'
# (apple/scripts/testflight.sh there): install each build from the TestFlight app over any network.
#
# Signs with the App Store Connect API key in ~/.pomtrader/asc.env (ASC_KEY_PATH / ASC_KEY_ID / ASC_ISSUER_ID), so no
# Xcode sign-in is needed. The build number is the time (yyyymmddHHMM), so every upload is newer than the last.
#   apple/scripts/testflight.sh            build + upload (needs the app record in App Store Connect)
#   apple/scripts/testflight.sh --archive  build + sign only (no upload)
#   apple/scripts/testflight.sh --no-app-group   leave the App Group out. Apple's API can't create one, and until it exists
#                                          in the developer account signing fails with "Authentication failed ... bearer
#                                          token". Widgets still sign in through the shared keychain; they only lose the
#                                          saved copy of the last glance. Builds from a copy, so the project is untouched.
set -euo pipefail
cd "$(dirname "$0")/.."
source ~/.pomtrader/asc.env
ARCHIVE_ONLY=0; NO_GROUP=0
for a in "$@"; do case "$a" in --archive) ARCHIVE_ONLY=1;; --no-app-group) NO_GROUP=1;; *) echo "unknown option $a"; exit 2;; esac; done
[[ -f "$ASC_KEY_PATH" && -n "${ASC_KEY_ID:-}" && -n "${ASC_ISSUER_ID:-}" ]] || { echo "~/.pomtrader/asc.env is missing ASC_KEY_PATH / ASC_KEY_ID / ASC_ISSUER_ID"; exit 1; }
AUTH=(-allowProvisioningUpdates -authenticationKeyPath "$ASC_KEY_PATH" -authenticationKeyID "$ASC_KEY_ID" -authenticationKeyIssuerID "$ASC_ISSUER_ID")
BUILD=$(date +%Y%m%d%H%M)
OUT=${TMPDIR:-/tmp}/procmon-testflight-$BUILD
mkdir -p "$OUT"
if (( NO_GROUP )); then
  rsync -a ./ "$OUT/src/"
  cd "$OUT/src"
  for e in App Widgets; do /usr/libexec/PlistBuddy -c "Delete :com.apple.security.application-groups" Config/$e.entitlements; done
fi
echo "building $BUILD -> $OUT"
xcodebuild -project Procmon.xcodeproj -scheme Procmon -configuration Release -destination 'generic/platform=iOS' \
  -archivePath "$OUT/Procmon.xcarchive" CURRENT_PROJECT_VERSION=$BUILD "${AUTH[@]}" archive | tail -5
(( ARCHIVE_ONLY )) && { echo "archived (not uploaded): $OUT/Procmon.xcarchive"; exit 0; }
xcodebuild -exportArchive -archivePath "$OUT/Procmon.xcarchive" -exportOptionsPlist scripts/ExportOptions-TestFlight.plist \
  -exportPath "$OUT/export" "${AUTH[@]}" | tail -5
echo "uploaded build $BUILD -- it shows in TestFlight once Apple finishes processing (usually 5-15 minutes)"
