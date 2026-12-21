#!/bin/sh
# Installs NetBridge for the current user, on any distribution.
#   ./install.sh                installs (asks for sudo only if system libraries are missing)
#   ./install.sh --uninstall    removes it; settings in ~/.netbridge are kept
set -e
cd "$(dirname "$0")"
DATA="${XDG_DATA_HOME:-$HOME/.local/share}"
APP="$DATA/netbridge"
BIN="$HOME/.local/bin/netbridge"
DESKTOP="$DATA/applications/netbridge.desktop"
ICON="$DATA/icons/hicolor/256x256/apps/netbridge.png"

if [ "$1" = "--uninstall" ]; then
  rm -rf "$APP"
  rm -f "$BIN" "$DESKTOP" "$ICON"
  echo "NetBridge has been removed. Settings and the SSH key are still in ~/.netbridge."
  exit 0
fi

have_libs() {
  python3 - 2>/dev/null <<'PY'
import sys
assert sys.version_info >= (3, 10)
import paramiko, gi
gi.require_version("Gtk", "3.0")
try:
    gi.require_version("WebKit2", "4.1")
except ValueError:
    gi.require_version("WebKit2", "4.0")
PY
}

if ! have_libs; then
  SUDO=""
  [ "$(id -u)" = 0 ] || SUDO="sudo"
  echo "Installing the system libraries NetBridge needs..."
  if command -v apt-get >/dev/null; then
    $SUDO apt-get update
    $SUDO apt-get install -y python3 python3-paramiko python3-gi gir1.2-gtk-3.0 openssh-client iproute2
    $SUDO apt-get install -y gir1.2-webkit2-4.1 || $SUDO apt-get install -y gir1.2-webkit2-4.0
  elif command -v dnf >/dev/null; then
    $SUDO dnf install -y python3 python3-paramiko python3-gobject gtk3 webkit2gtk4.1 openssh-clients iproute
  elif command -v pacman >/dev/null; then
    $SUDO pacman -S --needed --noconfirm python python-paramiko python-gobject gtk3 webkit2gtk-4.1 openssh iproute2
  elif command -v zypper >/dev/null; then
    $SUDO zypper -n install python3 python3-paramiko python3-gobject python3-gobject-Gdk typelib-1_0-Gtk-3_0 typelib-1_0-WebKit2-4_1 openssh-clients iproute2
  else
    echo "Unknown package manager. Install Python 3.10+, paramiko, PyGObject, GTK 3 and WebKit2GTK, then run this again." >&2
    exit 1
  fi
  have_libs || { echo "Python 3.10 or newer with paramiko and WebKit2GTK is still not available." >&2; exit 1; }
fi

rm -rf "$APP"
mkdir -p "$APP" "$(dirname "$BIN")" "$(dirname "$DESKTOP")" "$(dirname "$ICON")"
cp -r netbridge/. "$APP/"
cp netbridge.png "$ICON"
printf '#!/bin/sh\nexec python3 "%s/app.py" "$@"\n' "$APP" > "$BIN"
chmod 755 "$BIN"
sed "s|^Exec=.*|Exec=\"$BIN\"|" netbridge.desktop > "$DESKTOP"
command -v update-desktop-database >/dev/null && update-desktop-database "$DATA/applications" 2>/dev/null || true
echo "NetBridge is installed. Start it from the applications menu or run: $BIN"
