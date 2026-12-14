#!/bin/sh
# Installs Lumen for the current user: Python environment, app-menu entry and `lumen` command.
# The virtual camera is set up afterwards from inside the app (menu → Set Up Virtual Camera…).
set -e
HERE="$(cd "$(dirname "$(readlink -f "$0")")" && pwd)"
APP_ID=io.github.moorew.Lumen

# --- system packages (GTK 4, libadwaita, PyGObject, cairo, v4l2loopback)
missing=""
python3 -c 'import gi; gi.require_version("Gtk", "4.0"); gi.require_version("Adw", "1"); from gi.repository import Gtk, Adw' 2>/dev/null \
    || missing="$missing python3-gi gir1.2-gtk-4.0 gir1.2-adw-1"
python3 -c 'import cairo' 2>/dev/null || missing="$missing python3-gi-cairo"
python3 -c 'import venv, ensurepip' 2>/dev/null || command -v uv >/dev/null || missing="$missing python3-venv"
modinfo v4l2loopback >/dev/null 2>&1 || missing="$missing v4l2loopback-dkms"
if [ -n "$missing" ]; then
    echo "Lumen needs a few system packages first. On Ubuntu, Debian, Zorin, Mint or Pop!_OS run:"
    echo
    echo "    sudo apt install$missing"
    echo
    echo "(Fedora: sudo dnf install python3-gobject gtk4 libadwaita python3-cairo v4l2loopback)"
    echo "Then run ./install.sh again."
    exit 1
fi

# --- Python environment (uses the system's PyGObject, so it sees system site packages)
echo "Setting up the Python environment…"
if command -v uv >/dev/null; then
    [ -x "$HERE/.venv/bin/python" ] || uv venv -q --system-site-packages --python /usr/bin/python3 "$HERE/.venv"
    uv pip install -q --python "$HERE/.venv/bin/python" -r "$HERE/requirements.txt"
else
    [ -x "$HERE/.venv/bin/python" ] || /usr/bin/python3 -m venv --system-site-packages "$HERE/.venv"
    "$HERE/.venv/bin/pip" install -q -r "$HERE/requirements.txt"
fi

# --- launcher and app-menu entry
mkdir -p "$HOME/.local/bin" "$HOME/.local/share/applications"
ln -sf "$HERE/run.sh" "$HOME/.local/bin/lumen"
cat > "$HOME/.local/share/applications/$APP_ID.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Lumen
GenericName=Webcam Studio
Comment=Adjust, frame and restyle your webcam for any video app
Exec=$HERE/run.sh
Icon=camera-web
Terminal=false
Categories=AudioVideo;Video;
Keywords=webcam;camera;virtual camera;background;blur;
StartupWMClass=$APP_ID
DESKTOP
cat > "$HOME/.local/share/applications/$APP_ID.Controls.desktop" <<DESKTOP
[Desktop Entry]
Type=Application
Name=Lumen Controls
Comment=A small floating pad to pan and zoom Lumen Camera and switch the studio light
Exec=$HERE/run.sh --widget
Icon=camera-web
Terminal=false
Categories=AudioVideo;Video;
Keywords=webcam;camera;light;zoom;pan;
StartupWMClass=$APP_ID.Controls
DESKTOP
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true

echo
echo "Lumen is installed. Launch it from your app menu, or run: lumen"
echo "On first launch, click \"Set Up…\" in the banner to create the Lumen Camera virtual webcam."
