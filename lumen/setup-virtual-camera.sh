#!/bin/sh
# Creates the "Lumen Camera" virtual webcam (v4l2loopback) now and at every boot.
# Run as root (Lumen runs it through pkexec).
set -e

OPTS='devices=1 video_nr=10 card_label="Lumen Camera" exclusive_caps=1'

if ! modinfo v4l2loopback >/dev/null 2>&1; then
    echo "The v4l2loopback kernel module is not installed." >&2
    echo "Install it with:  sudo apt install v4l2loopback-dkms" >&2
    exit 3
fi

echo "v4l2loopback" > /etc/modules-load.d/lumen-v4l2loopback.conf
echo "options v4l2loopback $OPTS" > /etc/modprobe.d/lumen-v4l2loopback.conf

if grep -q '^v4l2loopback ' /proc/modules; then
    # Reload so our device label/options apply. Fails if another app is using a loopback device.
    if ! modprobe -r v4l2loopback; then
        echo "v4l2loopback is already loaded and in use (OBS's virtual camera?)." >&2
        echo "Close the app using it and try again, or reboot." >&2
        exit 4
    fi
fi

eval modprobe v4l2loopback $OPTS
echo "Lumen Camera is ready."
