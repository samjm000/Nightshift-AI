#!/bin/sh
# Build "Night Shift AI.app" and a drag-to-Applications DMG on an Apple Silicon or Intel Mac.
#
#   NIGHTSHIFT_BUILD_PYTHON      Python 3.12+ with pywebview and PyInstaller (default python3)
#   NIGHTSHIFT_CODESIGN_IDENTITY "Developer ID Application: …" to sign (optional)
#   NIGHTSHIFT_NOTARY_PROFILE    notarytool keychain profile to notarise (needs the identity)
#
# Git, GitHub CLI, Aider, LM Studio or Ollama, the provider CLIs and all model weights stay
# separate installs; none of them is bundled.
set -eu

if [ "$(uname -s)" != Darwin ]; then
    printf 'Build the NightShift application on a Mac.\n' >&2
    exit 1
fi

root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
build=$(mktemp -d)
trap 'rm -rf "$build"' EXIT HUP INT TERM
python_bin=${NIGHTSHIFT_BUILD_PYTHON:-python3}
arch=$("$python_bin" -c 'import platform, webview; print(platform.machine())')
case "$arch" in
    arm64|x86_64) ;;
    *) printf 'Unsupported Mac architecture: %s\n' "$arch" >&2; exit 1 ;;
esac
identity=${NIGHTSHIFT_CODESIGN_IDENTITY:-}
profile=${NIGHTSHIFT_NOTARY_PROFILE:-}
version=$("$python_bin" -c 'import tomllib; print(tomllib.load(open("'"$root"'/pyproject.toml", "rb"))["project"]["version"])')
name="Night Shift AI"
output="$root/dist/macos"
bundle="$output/$name.app"
archive="$output/NightShift-AI-$version-macOS-$arch.zip"
dmg="$output/NightShift-AI-$version-macOS-$arch.dmg"

if [ -n "$profile" ] && [ -z "$identity" ]; then
    printf 'Notarization requires NIGHTSHIFT_CODESIGN_IDENTITY.\n' >&2
    exit 2
fi

mkdir -p "$output"
rm -rf "$bundle" "$archive" "$dmg"

# The app icon, from the Zz logo.
iconset="$build/NightShift.iconset"
mkdir -p "$iconset"
for size in 16 32 128 256 512; do
    sips -z "$size" "$size" "$root/packaging/icons/icon-1024.png" --out "$iconset/icon_${size}x${size}.png" >/dev/null
    double=$((size * 2))
    sips -z "$double" "$double" "$root/packaging/icons/icon-1024.png" --out "$iconset/icon_${size}x${size}@2x.png" >/dev/null
done
iconutil -c icns "$iconset" -o "$build/NightShift.icns"

set -- --noconfirm --onedir --windowed --target-arch "$arch" --name "$name" \
    --icon "$build/NightShift.icns" \
    --osx-bundle-identifier io.github.samjm000.nightshift \
    --add-data "$root/LICENSE:." \
    --add-data "$root/src/nightshift/webapp/static:nightshift/webapp/static" \
    --paths "$root/src" --specpath "$build" --workpath "$build/work" --distpath "$output"
if [ -n "$identity" ]; then
    set -- "$@" --codesign-identity "$identity"
fi
"$python_bin" -m PyInstaller "$@" "$root/packaging/desktop_entry.py"
/usr/libexec/PlistBuddy -c "Set :CFBundleShortVersionString $version" "$bundle/Contents/Info.plist" 2>/dev/null || true
/usr/libexec/PlistBuddy -c "Add :NSHumanReadableCopyright string 'Doctors that Code · MIT licence'" \
    "$bundle/Contents/Info.plist" 2>/dev/null || true
# The plist edit invalidates PyInstaller's signature, and Apple Silicon won't run an app with a
# broken one: sign the finished bundle with the Developer ID (hardened runtime), or ad hoc.
if [ -n "$identity" ]; then
    codesign --force --deep --options runtime --timestamp --sign "$identity" "$bundle"
else
    codesign --force --deep --sign - "$bundle"
fi
codesign --verify --deep --strict "$bundle"
"$bundle/Contents/MacOS/$name" --help >/dev/null

# Drag-to-Applications disk image.
stage="$build/dmg"
mkdir -p "$stage"
ditto "$bundle" "$stage/$name.app"
ln -s /Applications "$stage/Applications"
hdiutil create -quiet -volname "$name" -srcfolder "$stage" -ov -format UDZO "$dmg"
if [ -n "$identity" ]; then
    codesign --force --timestamp --sign "$identity" "$dmg"
fi
if [ -n "$profile" ]; then
    xcrun notarytool submit "$dmg" --keychain-profile "$profile" --wait
    xcrun stapler staple "$dmg"
    xcrun stapler validate "$dmg"
    xcrun stapler staple "$bundle"
fi

ditto -c -k --sequesterRsrc --keepParent "$bundle" "$archive"
du -h "$dmg" "$archive"
shasum -a 256 "$dmg" "$archive" | tee "$output/SHA256SUMS.txt"
