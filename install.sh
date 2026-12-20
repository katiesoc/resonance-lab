#!/usr/bin/env bash
# Resonance Lab installer for XFCE (per-user, no root needed).
#
#   ./install.sh              install or update Resonance Lab
#   ./install.sh --uninstall  remove it again
#
# What it installs (all under your home folder):
#   ~/.local/share/resonance-lab/            the app (code, web UI, icon)
#   ~/.local/bin/resonance-lab               desktop launcher command
#   ~/.local/bin/resonance-lab-web           web interface launcher command
#   ~/.local/share/applications/resonance-lab.desktop       Applications menu entry
#   ~/.local/share/applications/resonance-lab-web.desktop   Applications menu entry (web)
#   ~/.local/share/icons/hicolor/128x128/apps/resonance-lab.png

set -euo pipefail

APP_ID="resonance-lab"
APP_NAME="Resonance Lab"
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

DATA_HOME="${XDG_DATA_HOME:-$HOME/.local/share}"
APP_DIR="$DATA_HOME/$APP_ID"
BIN_DIR="$HOME/.local/bin"
DESKTOP_DIR="$DATA_HOME/applications"
ICON_DIR="$DATA_HOME/icons/hicolor/128x128/apps"

refresh_caches() {
  if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
  fi
  if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -q -t "$DATA_HOME/icons/hicolor" >/dev/null 2>&1 || true
  fi
}

uninstall() {
  rm -rf "$APP_DIR"
  rm -f "$BIN_DIR/resonance-lab" "$BIN_DIR/resonance-lab-web"
  rm -f "$DESKTOP_DIR/resonance-lab.desktop" "$DESKTOP_DIR/resonance-lab-web.desktop"
  rm -f "$ICON_DIR/resonance-lab.png"
  refresh_caches
  echo "$APP_NAME has been uninstalled."
}

case "${1:-}" in
  --uninstall|-u)
    uninstall
    exit 0
    ;;
  --help|-h)
    echo "Usage: ./install.sh [--uninstall]"
    echo "Installs $APP_NAME for the current user and adds it to the XFCE Applications menu."
    exit 0
    ;;
  "")
    ;;
  *)
    echo "error: unknown option '$1' (try ./install.sh --help)" >&2
    exit 2
    ;;
esac

# --- requirements --------------------------------------------------------- #
if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 is required." >&2
  exit 1
fi

if ! python3 - <<'PY'
import importlib
missing = []
for module, package in (("numpy", "python3-numpy"), ("cairo", "python3-gi-cairo"), ("gi", "python3-gi")):
    try:
        importlib.import_module(module)
    except Exception:
        missing.append(package)
if missing:
    print("Missing Python packages: " + ", ".join(missing))
    raise SystemExit(1)
PY
then
  echo "error: install the missing packages first, e.g.:" >&2
  echo "       sudo apt install python3-numpy python3-gi python3-gi-cairo" >&2
  exit 1
fi

if ! command -v ffmpeg >/dev/null 2>&1 || ! command -v ffprobe >/dev/null 2>&1; then
  echo "warning: ffmpeg/ffprobe not found — analysing audio and video files will not work" >&2
  echo "         until you install it: sudo apt install ffmpeg" >&2
fi

# --- copy the application -------------------------------------------------- #
echo "Installing $APP_NAME to $APP_DIR ..."
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR/.." "$BIN_DIR" "$DESKTOP_DIR" "$ICON_DIR"
mkdir -p "$APP_DIR"
cp "$SRC_DIR/resonance_lab.py" "$APP_DIR/"
cp -r "$SRC_DIR/rl_core" "$APP_DIR/"
find "$APP_DIR" -name "__pycache__" -type d -prune -exec rm -rf {} + 2>/dev/null || true
mkdir -p "$APP_DIR/assets"
cp "$SRC_DIR/assets/icon.png" "$APP_DIR/assets/icon.png"
cp "$SRC_DIR/README.md" "$APP_DIR/README.md" 2>/dev/null || true
cp "$SRC_DIR/LICENSE" "$APP_DIR/LICENSE" 2>/dev/null || true
# make sure the default output folder exists
mkdir -p "$APP_DIR/output"
chmod +x "$APP_DIR/resonance_lab.py"

# --- icon ------------------------------------------------------------------ #
cp "$SRC_DIR/assets/icon.png" "$ICON_DIR/$APP_ID.png"

# --- command-line launchers ------------------------------------------------ #
cat > "$BIN_DIR/resonance-lab" <<EOF
#!/usr/bin/env bash
# $APP_NAME — desktop app launcher (installed by install.sh)
exec python3 "$APP_DIR/resonance_lab.py" "\$@"
EOF
cat > "$BIN_DIR/resonance-lab-web" <<EOF
#!/usr/bin/env bash
# $APP_NAME — web interface launcher (installed by install.sh)
exec python3 "$APP_DIR/resonance_lab.py" web "\$@"
EOF
chmod +x "$BIN_DIR/resonance-lab" "$BIN_DIR/resonance-lab-web"

# --- XFCE Applications menu entries ---------------------------------------- #
cat > "$DESKTOP_DIR/$APP_ID.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=$APP_NAME
GenericName=Voice Pitch Analyzer
Comment=Private voice pitch analysis with graphs — nothing is ever played aloud
Exec="$BIN_DIR/resonance-lab" %F
Icon=$APP_ID
Terminal=false
Categories=AudioVideo;Audio;
MimeType=audio/mpeg;audio/x-wav;audio/wav;audio/mp4;audio/ogg;audio/flac;audio/x-flac;video/mp4;video/quicktime;video/webm;video/x-matroska;video/x-msvideo;
StartupNotify=true
StartupWMClass=ResonanceLab
EOF

cat > "$DESKTOP_DIR/$APP_ID-web.desktop" <<EOF
[Desktop Entry]
Type=Application
Version=1.0
Name=$APP_NAME (Web)
GenericName=Voice Pitch Analyzer in your browser
Comment=Open the $APP_NAME web interface — pick a file, press Process, view results
Exec="$BIN_DIR/resonance-lab-web"
Icon=$APP_ID
Terminal=true
Categories=AudioVideo;Audio;
StartupNotify=false
EOF
chmod +x "$DESKTOP_DIR/$APP_ID.desktop" "$DESKTOP_DIR/$APP_ID-web.desktop"
refresh_caches

echo
echo "$APP_NAME is installed."
echo "  Applications menu  ->  Sound & Video  ->  $APP_NAME  (and  $APP_NAME (Web))"
echo "  or run:  $BIN_DIR/resonance-lab        (desktop app)"
echo "           $BIN_DIR/resonance-lab-web    (web interface)"
echo
echo "Privacy: temporary outputs (PNG/MP3) are deleted automatically when you close the app."
echo "To remove everything again: ./install.sh --uninstall"
