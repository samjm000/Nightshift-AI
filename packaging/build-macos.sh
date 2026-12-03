#!/bin/sh
set -eu

if [ "$(uname -s)" != Darwin ] || [ "$(uname -m)" != arm64 ]; then
    printf 'Build the NightShift application on an Apple Silicon Mac.\n' >&2
    exit 1
fi

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT HUP INT TERM
python_bin=${NIGHTSHIFT_BUILD_PYTHON:-python3}
identity=${NIGHTSHIFT_CODESIGN_IDENTITY:-}
profile=${NIGHTSHIFT_NOTARY_PROFILE:-}
output="$root/dist/macos"
bundle="$output/NightShift.app"
archive="$output/NightShift-macOS-arm64.zip"

if [ -n "$profile" ] && [ -z "$identity" ]; then
    printf 'Notarization requires NIGHTSHIFT_CODESIGN_IDENTITY.\n' >&2
    exit 2
fi

"$python_bin" -c 'import platform, webview; assert platform.machine() == "arm64"'
mkdir -p "$output"
set -- --noconfirm --onedir --windowed --target-arch arm64 --name NightShift \
    --osx-bundle-identifier io.github.samjm000.nightshift \
    --add-data "$root/LICENSE:." \
    --add-data "$root/src/nightshift/webapp/static:nightshift/webapp/static" \
    --paths "$root/src" --specpath "$build" --workpath "$build/work" --distpath "$output"
if [ -n "$identity" ]; then
    set -- "$@" --codesign-identity "$identity"
fi
"$python_bin" -m PyInstaller "$@" "$root/packaging/desktop_entry.py"
codesign --verify --deep --strict "$bundle"
"$bundle/Contents/MacOS/NightShift" --help >/dev/null

if [ -n "$profile" ]; then
    ditto -c -k --sequesterRsrc --keepParent "$bundle" "$build/notarize.zip"
    xcrun notarytool submit "$build/notarize.zip" --keychain-profile "$profile" --wait
    xcrun stapler staple "$bundle"
    xcrun stapler validate "$bundle"
fi

ditto -c -k --sequesterRsrc --keepParent "$bundle" "$archive"
du -h "$archive"
shasum -a 256 "$archive"
