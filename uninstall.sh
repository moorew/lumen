#!/bin/sh
# Removes Lumen's launcher, app-menu entry, autostart entry and (optionally) the virtual camera config.
APP_ID=io.github.moorew.Lumen
rm -f "$HOME/.local/bin/lumen" \
      "$HOME/.local/share/applications/$APP_ID.desktop" \
      "$HOME/.local/share/applications/$APP_ID.Controls.desktop" \
      "$HOME/.config/autostart/$APP_ID.desktop"
update-desktop-database "$HOME/.local/share/applications" 2>/dev/null || true
echo "Removed Lumen's launcher and menu entries. Your settings are in ~/.config/lumen (delete it to reset)."
if [ -f /etc/modprobe.d/lumen-v4l2loopback.conf ]; then
    echo "To also remove the virtual camera:"
    echo "    sudo rm /etc/modprobe.d/lumen-v4l2loopback.conf /etc/modules-load.d/lumen-v4l2loopback.conf"
    echo "    sudo modprobe -r v4l2loopback"
fi
