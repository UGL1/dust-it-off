#!/usr/bin/env bash
# Build the macOS package of "Dust It Off!" (Apple Silicon only: PyTorch has no Intel Mac build)
#   1. dist/Dust It Off.app                     the app (PyInstaller, packaging/dust_it_off_macos.spec)
#   2. code signature                           Developer ID if MACOS_SIGN_IDENTITY is set, else ad hoc
#   3. dist/DustItOff-<v>-macos-arm64.dmg       the disk image (app + Applications shortcut)
#   4. notarization + stapling                  if NOTARY_PROFILE, or APPLE_ID + APPLE_TEAM_ID +
#                                               APPLE_APP_PASSWORD, are set (needs a Developer ID)
# Run from anywhere:  bash packaging/build_macos.sh
#
# Environment:
#   FFMPEG_DIR           folder with static ffmpeg + ffprobe builds (default: the ones on the PATH)
#   MACOS_SIGN_IDENTITY  e.g. "Developer ID Application: Name (TEAMID)"; unset = ad hoc signature
#                        (the app runs, but Gatekeeper asks to confirm it on other Macs)
#   NOTARY_PROFILE       a profile saved with `xcrun notarytool store-credentials`
#   APPLE_ID / APPLE_TEAM_ID / APPLE_APP_PASSWORD   the same, without a saved profile (CI)
set -euo pipefail
cd "$(dirname "$0")/.."

[[ "$(uname -s)" == Darwin && "$(uname -m)" == arm64 ]] || { echo "Build on an Apple Silicon Mac" >&2; exit 1; }

uv sync --group build
uv run --group build pyinstaller packaging/dust_it_off_macos.spec --noconfirm \
    --workpath build/pyinstaller-macos --distpath dist

APP="dist/Dust It Off.app"
VERSION=$(uv run python -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
DMG="dist/DustItOff-$VERSION-macos-arm64.dmg"

if [[ -n "${MACOS_SIGN_IDENTITY:-}" ]]; then
    echo "Signing with $MACOS_SIGN_IDENTITY"
    codesign --force --deep --options runtime --timestamp \
        --entitlements packaging/macos/entitlements.plist -s "$MACOS_SIGN_IDENTITY" "$APP"
else
    echo "No MACOS_SIGN_IDENTITY: ad hoc signature"
    codesign --force --deep -s - "$APP"
fi
codesign --verify --deep --strict "$APP"

echo "Building $DMG"
staging=$(mktemp -d)
trap 'rm -rf "$staging"' EXIT
ditto "$APP" "$staging/Dust It Off.app"
ln -s /Applications "$staging/Applications"
rm -f "$DMG"
hdiutil create -volname "Dust It Off" -srcfolder "$staging" -ov -format UDZO "$DMG"

if [[ -n "${MACOS_SIGN_IDENTITY:-}" ]]; then
    codesign --force --timestamp -s "$MACOS_SIGN_IDENTITY" "$DMG"
    if [[ -n "${NOTARY_PROFILE:-}" ]]; then
        notary=(--keychain-profile "$NOTARY_PROFILE")
    elif [[ -n "${APPLE_ID:-}" && -n "${APPLE_TEAM_ID:-}" && -n "${APPLE_APP_PASSWORD:-}" ]]; then
        notary=(--apple-id "$APPLE_ID" --team-id "$APPLE_TEAM_ID" --password "$APPLE_APP_PASSWORD")
    else
        notary=()
    fi
    if (( ${#notary[@]} )); then
        echo "Notarizing $DMG (a few minutes)"
        xcrun notarytool submit "$DMG" "${notary[@]}" --wait
        xcrun stapler staple "$DMG"
    else
        echo "Not notarized: set NOTARY_PROFILE or APPLE_ID / APPLE_TEAM_ID / APPLE_APP_PASSWORD" >&2
    fi
fi
echo "Done: $DMG"
