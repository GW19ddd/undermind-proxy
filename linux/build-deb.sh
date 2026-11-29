#!/bin/bash
# Build undermind-proxy .deb (amd64). Run inside Ubuntu/Debian with dpkg-deb available.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SRC="$ROOT/src"
OUT="$ROOT/dist"
# Build in a native Linux temp dir: /mnt/<drive> is mounted with 0777 and
# dpkg-deb refuses a control directory with those permissions.
BUILD="${TMPDIR:-/tmp}/undermind-proxy-deb-build"
VERSION="1.0.1"
PKG="$BUILD/undermind-proxy_${VERSION}_amd64"
DEB="$OUT/undermind-proxy_${VERSION}_amd64.deb"

rm -rf "$BUILD" "$DEB"
mkdir -p "$PKG/DEBIAN" \
         "$PKG/usr/bin" \
         "$PKG/usr/lib/undermind-proxy" \
         "$PKG/usr/share/applications" \
         "$PKG/usr/share/doc/undermind-proxy" \
         "$PKG/usr/share/icons/hicolor/256x256/apps"

cp "$SRC"/*.py "$PKG/usr/lib/undermind-proxy/"
cp "$SRC/undermind_logo.png" "$SRC/undermind_logo.ico" "$SRC/token.txt.example" \
   "$PKG/usr/lib/undermind-proxy/"
cp "$SRC/undermind_logo.png" "$PKG/usr/share/icons/hicolor/256x256/apps/undermind-proxy.png"
cp "$ROOT/README.md" "$PKG/usr/share/doc/undermind-proxy/README.md"
cp "$ROOT/linux/DEBIAN/control" "$PKG/DEBIAN/control"
cp "$ROOT/linux/DEBIAN/postinst" "$PKG/DEBIAN/postinst"
cp "$ROOT/linux/undermind-mcp" "$PKG/usr/bin/undermind-mcp"
cp "$ROOT/linux/undermind-desktop" "$PKG/usr/bin/undermind-desktop"
cp "$ROOT/linux/undermind-proxy.desktop" "$PKG/usr/share/applications/undermind-proxy.desktop"

# /mnt/<drive> mounts directories as 0777; dpkg-deb rejects that for DEBIAN/.
find "$PKG" -type d -exec chmod 755 {} +
chmod 755 "$PKG/DEBIAN/postinst" "$PKG/usr/bin/undermind-mcp" "$PKG/usr/bin/undermind-desktop"
chmod 644 "$PKG/usr/lib/undermind-proxy/"* "$PKG/usr/share/applications/"* \
           "$PKG/usr/share/doc/undermind-proxy/"* \
           "$PKG/usr/share/icons/hicolor/256x256/apps/"* "$PKG/DEBIAN/control"

mkdir -p "$OUT"
dpkg-deb --build --root-owner-group "$PKG" "$DEB"

echo "===== PACKAGE INFO ====="
dpkg-deb --info "$DEB"
echo "===== PACKAGE CONTENTS ====="
dpkg-deb --contents "$DEB"
echo "===== DONE ====="
echo "$DEB"
