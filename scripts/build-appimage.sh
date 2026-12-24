#!/usr/bin/env bash
set -euo pipefail

VERSION="${1:-v7.2}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

python -m pip install --upgrade pip
python -m pip install -r requirements.txt pyinstaller

rm -rf build dist AppDir
python -m PyInstaller \
  --noconfirm \
  --clean \
  --windowed \
  --name atx-splitter \
  atx.py

mkdir -p AppDir/usr/bin
cp -a dist/atx-splitter/. AppDir/usr/bin/
cp packaging/atx-splitter.desktop AppDir/atx-splitter.desktop
cp packaging/atx-splitter.svg AppDir/atx-splitter.svg
ln -s usr/bin/atx-splitter AppDir/AppRun

if [ ! -x appimagetool ]; then
  curl -L -o appimagetool \
    https://github.com/AppImage/appimagetool/releases/download/continuous/appimagetool-x86_64.AppImage
  chmod +x appimagetool
fi

ARCH=x86_64 ./appimagetool --appimage-extract-and-run AppDir \
  "AT-X-Splitter-${VERSION}-x86_64.AppImage"
