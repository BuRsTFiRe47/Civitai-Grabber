#!/usr/bin/env bash
# Civitai Grabber - Linux kurulum / Linux installer
#   ./install.sh              kullanıcı dizinine kur / install for the current user
#   ./install.sh --uninstall  kaldır / remove (ayarlar 'config' klasörü de silinir / settings in 'config' go too)
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
DEST="${CIVITAI_GRABBER_PREFIX:-$HOME/.local/opt/CivitaiGrabber}"
APPS="${XDG_DATA_HOME:-$HOME/.local/share}/applications"
ICONS="${XDG_DATA_HOME:-$HOME/.local/share}/icons/hicolor/256x256/apps"
BIN="$HOME/.local/bin"

if [ "${1:-}" = "--uninstall" ]; then
  rm -rf "$DEST"
  rm -f "$APPS/civitai-grabber.desktop" "$ICONS/civitai-grabber.png" "$BIN/civitai-grabber"
  command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" || true
  echo "Kaldırıldı / Removed: $DEST"
  exit 0
fi

[ -x "$HERE/CivitaiGrabber/CivitaiGrabber" ] || { echo "CivitaiGrabber/CivitaiGrabber bulunamadı / not found next to install.sh" >&2; exit 1; }

# Ayarlar exe'nin yanındaki 'config' klasöründe durur: güncellerken korunur.
# Settings live in 'config' next to the program: kept when upgrading.
mkdir -p "$DEST" "$APPS" "$ICONS" "$BIN"
if [ -d "$DEST/config" ]; then mv "$DEST/config" "$DEST.config.keep"; fi
rm -rf "$DEST"
mkdir -p "$DEST"
cp -a "$HERE/CivitaiGrabber/." "$DEST/"
if [ -d "$DEST.config.keep" ]; then mv "$DEST.config.keep" "$DEST/config"; fi
chmod +x "$DEST/CivitaiGrabber"

cp "$HERE/icon.png" "$ICONS/civitai-grabber.png"
ln -sf "$DEST/CivitaiGrabber" "$BIN/civitai-grabber"
sed -e "s|@EXEC@|$DEST/CivitaiGrabber|g" -e "s|@ICON@|$ICONS/civitai-grabber.png|g" \
    "$HERE/civitai-grabber.desktop.in" > "$APPS/civitai-grabber.desktop"
chmod +x "$APPS/civitai-grabber.desktop"
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$APPS" || true

echo "Kuruldu / Installed: $DEST"
echo "Menüde 'Civitai Grabber' / find it in your app menu, or run: civitai-grabber"
echo "Açılmazsa / If it does not start: libxcb-cursor0 (Debian/Ubuntu) | xcb-util-cursor (Arch/CachyOS) | xcb-util-cursor (Fedora)"
