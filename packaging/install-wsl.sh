#!/bin/sh
set -eu

if [ ! -d /mnt/wslg ]; then
    printf 'NightShift requires WSL 2 with WSLg. Run wsl --update in PowerShell.\n' >&2
    exit 1
fi

. /etc/os-release
if [ "$ID" != ubuntu ] || [ "$VERSION_ID" != 24.04 ]; then
    printf 'Install NightShift in Ubuntu 24.04.\n' >&2
    exit 1
fi

sudo apt-get update
sudo apt-get install -y git python3.12-venv libnss3 libasound2t64 \
    libgl1 libegl1 libdbus-1-3 libfontconfig1 libglib2.0-0t64 libx11-xcb1 \
    libxcb-cursor0 libxcb-icccm4 libxcb-keysyms1 libxcb-render-util0 \
    libxcb-xinerama0 libxcb-xkb1 libxkbcommon-x11-0

install_root="$HOME/.local/share/nightshift-app"
mkdir -p "$install_root"
release=$(mktemp -d "$install_root/install.XXXXXXXX")
trap 'rm -rf -- "$release"' EXIT
python3.12 -m venv "$release/venv"
"$release/venv/bin/python" -m pip install '.[linux-desktop]'
"$release/venv/bin/python" -m pip check
"$release/venv/bin/nightshift" --help >/dev/null
ln -s "$release/venv" "$release/current"
mv -Tf -- "$release/current" "$install_root/current"
trap - EXIT
