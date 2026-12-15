# Lumen

**A webcam studio for Linux.** Lumen improves and restyles your webcam picture, then makes the
result available to every video app as a virtual webcam called **Lumen Camera**. That includes
Zoom, Google Meet, Teams, Discord, Slack, OBS and any browser.

It runs on your computer, with no account, cloud service or telemetry.

![Lumen's main window: the live preview with portrait blur and a name tag, beside the Image settings](docs/screenshots/main.png)

## Features

- **Image:** exposure, brightness, contrast, gamma, temperature, tint, saturation, vibrance,
  sharpen or soften, a low-light boost, and automatic exposure that keeps your face well lit.
- **Background:** portrait blur, privacy blur, or replace it with an image or a solid colour.
  Uses AI person detection, or a green/blue screen if you have one.
- **Framing:** manual zoom and pan, *Follow face* (keeps you centred as you move) and *Auto zoom*
  (also keeps you at a consistent size).
- **Lighting:** a spotlight that lights you and gently darkens the room, plus a vignette.
- **Looks:** 12 built-in colour styles with live previews and an intensity slider. You can import
  your own `.cube` LUTs.
- **Overlays:** a name tag (title, subtitle, accent colour) and a logo or watermark.
- **Camera control:** choose the device and capture resolution, rotate or straighten the picture,
  and change the webcam's own hardware settings (white balance, power-line frequency, etc.).
- **Presets:** save and switch between named setups.
- **Studio light:** turn a SmallRig Bluetooth light on and off and set its brightness and colour
  temperature from Lumen (optional; see [Studio light](#studio-light)). It can also appear in
  Home Assistant as a light (see [Home Assistant](#home-assistant)).
- **Lumen Controls:** a small floating pad to pan, zoom, switch and dim the light during a call, without
  opening the window. It's touch-friendly (see [Lumen Controls](#lumen-controls-desktop-widget)).
- **Privacy:** a one-click camera-off button. When the window is closed, the webcam only turns on
  while an app is actually using Lumen Camera.

## Screenshots

| | |
|---|---|
| ![Background page: portrait blur and AI person detection](docs/screenshots/background.png) | ![Looks page: 12 colour styles with live previews](docs/screenshots/looks.png) |
| **Background:** blur or replace what's behind you | **Looks:** colour styles, previewed on your own picture |
| ![Light page: studio light switch, brightness, colour temperature, presets and Home Assistant](docs/screenshots/light.png) | ![Lumen Controls floating widget](docs/screenshots/widget.png) |
| **Light:** the studio light and Home Assistant | **Lumen Controls:** the floating, touch-friendly widget |

<details>
<summary>More: framing, overlays, camera and widget settings</summary>

![Framing page](docs/screenshots/framing.png)
![Overlays page](docs/screenshots/overlays.png)
![Camera page](docs/screenshots/camera.png)
![Widget page](docs/screenshots/widget-settings.png)

</details>

The camera picture in the screenshots is a stock photo (Getty Images, via [Unsplash](https://unsplash.com/photos/hpy1F_81BDQ)).

## Requirements

- Linux with GTK 4.12+ and libadwaita 1.5+, for example Ubuntu 24.04+, Debian 13+, Fedora 40+,
  Zorin OS 18, Linux Mint 22 or Pop!_OS 24.04. It works best on GNOME but runs on any desktop.
- Python 3.10 or newer.
- A USB webcam (any UVC camera).
- The `v4l2loopback` kernel module, which provides the virtual camera.

## Install

**1. Install the system packages**

Ubuntu, Debian, Zorin, Mint, Pop!_OS:

```sh
sudo apt install git python3-venv python3-gi python3-gi-cairo gir1.2-gtk-4.0 gir1.2-adw-1 v4l2loopback-dkms
```

Fedora (v4l2loopback is in [RPM Fusion](https://rpmfusion.org/Configuration)):

```sh
sudo dnf install git python3-gobject python3-cairo gtk4 libadwaita v4l2loopback
```

**2. Get Lumen and install it**

```sh
git clone https://github.com/moorew/lumen.git ~/.local/share/lumen-app
cd ~/.local/share/lumen-app
./install.sh
```

`install.sh` creates a private Python environment inside the folder (MediaPipe, OpenCV and NumPy,
about 600 MB, plus `bleak` and `cryptography` for the studio light), adds **Lumen** to your app menu and puts a `lumen` command in `~/.local/bin`. It
doesn't need root. If something is missing, it tells you which package to install.

**3. Create the virtual camera (once)**

Open Lumen. A banner says the virtual camera isn't set up yet. Click **Set Up…** and enter your
password. This loads `v4l2loopback` with a device named *Lumen Camera* and configures it to load
at every boot. To do it yourself instead, run:

```sh
sudo sh lumen/setup-virtual-camera.sh
```

**4. Pick "Lumen Camera" in your video app**

In Zoom, Meet, Teams, Discord or OBS, choose **Lumen Camera** as your camera. Any change you make in
Lumen shows up there immediately.

### Updating

```sh
cd ~/.local/share/lumen-app && git pull && ./install.sh
```

### Uninstalling

```sh
cd ~/.local/share/lumen-app && ./uninstall.sh
```

Then delete the folder. Your settings are in `~/.config/lumen`. `uninstall.sh` prints the two
commands that remove the virtual camera configuration.

## Running in the background

Closing the window doesn't quit Lumen. It keeps running so Lumen Camera stays available, and:

- **Your webcam stays off until an app starts using Lumen Camera.** It turns on when an app
  connects, and off again a few seconds after the last app disconnects. Lumen idles the rest of the time.
- An open window left in the background doesn't keep the webcam on either. After two minutes
  without focus, the preview pauses (unless an app is using Lumen Camera); click the window to resume.
- To change settings, open **Lumen** from the app menu again. To stop it completely, choose **Quit**
  from the main menu or press <kbd>Ctrl</kbd>+<kbd>Q</kbd>.
- Turn on **Camera → Background running → Start at login** to have Lumen Camera available as soon
  as you log in. Lumen then starts with no window.
- To make closing the window quit Lumen, turn off **Keep running when closed**.

Most webcams take 1–3 seconds to start, so apps see a brief "Starting camera…" card when they connect.

## Studio light

Lumen can control a SmallRig light that normally uses the **SmallGoGo** app, for example the
RC 120B bi-colour panel, over your computer's Bluetooth. It has been tested with the RC 120B.
These lights are Bluetooth Mesh devices, and a light can belong to only one app at a time.

1. In SmallGoGo, delete the light (or factory-reset it). Close SmallGoGo on your phone.
2. In Lumen, open the **Light** page, turn on **Control a studio light**, click **Pair…** and
   keep the light powered for about 20 seconds.
3. Use the switch, the sliders or a preset. The lightbulb button in the header bar turns it on and off.

Lumen keeps one Bluetooth connection open while it runs (including in the background), and
reconnects by itself if the light loses power. The network keys are saved in
`~/.config/lumen/studio-light/mesh.json`; if you delete that file you need to reset the light
before pairing it again.

For troubleshooting there is a command-line tool (quit Lumen first, as the light accepts one
connection at a time): `.venv/bin/python -m lumen.studiolight scan | status | on | off | set -b 50 -k 4300`.

### Home Assistant

Lumen can make the studio light a light entity in Home Assistant, which you can switch, dim and set
the colour temperature of from dashboards and automations. It uses MQTT discovery, so Home Assistant
needs the MQTT integration and a broker (for example the Mosquitto add-on).

1. Create `~/.config/lumen/mqtt.env` with your broker's details, and make it readable only by you
   (`chmod 600 ~/.config/lumen/mqtt.env`):

   ```sh
   MQTT_HOST=192.168.1.10
   MQTT_PORT=1883
   MQTT_USER=lumen
   MQTT_PASSWORD=your-password
   # optional, if you changed it in Home Assistant:
   # MQTT_DISCOVERY_PREFIX=homeassistant
   ```

2. In Lumen, open the **Light** page and turn on **Share with Home Assistant**. The **Status** row
   below it shows whether Lumen has reached the broker.
3. The light appears in Home Assistant as **Studio Light Control** (SmallRig RC 120B).

The broker details never go into Lumen's settings or presets. The entity is only available while
Lumen is running and connected to the light; if Lumen quits or loses the light, Home Assistant shows it
as unavailable. Changes made in Lumen, the widget or Home Assistant show up in all of them. Lumen uses
the topics `lumen/studio_light/state`, `/set` and `/availability`.

The protocol comes from [vaultmastr/studio-lights](https://github.com/vaultmastr/studio-lights) and
[poncho-dlv/klixa-lan-devices](https://github.com/poncho-dlv/klixa-lan-devices).

## Lumen Controls (desktop widget)

<img src="docs/screenshots/widget.png" alt="Lumen Controls: pan and zoom buttons around the light switch, with brightness and colour sliders" width="360" align="right">

A small floating square for use during a call, without opening Lumen's window: arrows to pan, **+**/**−**
to zoom (hold a button to keep going), the round button in the middle switches the studio light, the
bottom-left button resets the framing and the bottom-right one closes the widget. The two sliders beside
the pad set the light's brightness and colour (warm at the bottom, cool at the top). Turn it on and set
its button size on Lumen's **Widget** page (about 96 px or more for a touchscreen), or open **Lumen Controls**
from the app menu or with `lumen --widget`. Drag it by its edge; it stays above other windows, on every
workspace, and opens where you left it.

The widget is a remote for the Lumen that's already running (if Lumen isn't running, the middle button
starts it), so the light keeps its single Bluetooth connection in Lumen. Panning while *Follow face* or
*Auto zoom* is on switches to manual framing from the current shot.

<br clear="right">

## Troubleshooting

**Lumen Camera doesn't appear in my app.** Lumen must be running (the window can be closed).
The device only advertises itself while Lumen is feeding it, which is what lets browsers detect
it. Restart the video app after starting Lumen, or reselect the camera.

**"Set Up" fails, or the virtual camera disappears after a reboot, on a Secure Boot machine.**
`v4l2loopback-dkms` builds a kernel module that must be signed. During installation Ubuntu asks
you to create a MOK password and enrol the key at the next boot. If you skipped that, run
`sudo dpkg-reconfigure v4l2loopback-dkms` and reboot. Some newer Ubuntu-based releases ship a
pre-signed module with the kernel (`linux-modules-extra` / `linux-main-modules-v4l2loopback`), which avoids this.

**OBS's virtual camera stopped working, or setup says v4l2loopback is in use.** OBS and Lumen
share the same kernel module. Close OBS, run the setup again, then reopen OBS. You can also have
OBS capture from *Lumen Camera* and add your scenes on top.

**"Camera is busy or unavailable".** Another app is using your webcam directly. In that app, switch
the camera to Lumen Camera instead of the physical webcam.

**Flatpak apps (Discord, Zoom, browsers from Flathub).** These need camera access, usually through
`--device=all`. Flatseal can grant it if Lumen Camera doesn't show up.

**It's slow.** Turn on *Show performance stats* on the Camera page. 1080p capture is the best
balance. With a 4K camera, Lumen decodes each frame at half or quarter size whenever the output doesn't
need every pixel, so 4K only costs more once you zoom in past about 2×. An output size of 1280×720 is
plenty for video calls and roughly halves the work of every effect. The costliest effects are a look
(colour style), background blur and Low light; turn off the ones you don't need.

## How it works

Lumen reads the webcam through OpenCV and talks to the camera's own controls through V4L2. Each frame
passes through framing, colour, background separation (MediaPipe selfie segmentation), looks
(3D LUTs), lighting and overlays. It then goes to a v4l2loopback device as I420 video. With the
window closed, Lumen watches v4l2loopback's client-usage events to know when an app is streaming,
and only opens the webcam then.

| File | Purpose |
|---|---|
| `lumen/ui.py` | GTK 4 / libadwaita interface, background running and autostart |
| `lumen/pipeline.py` | Capture → effects → virtual camera, on a worker thread |
| `lumen/effects.py` | All image processing |
| `lumen/v4l2.py` | Device discovery, capture modes, hardware controls, loopback output and usage events |
| `lumen/widget.py` | Lumen Controls, the floating widget; it drives the running Lumen through its D-Bus actions |
| `lumen/studiolight/` | Studio light: Bluetooth Mesh provisioning and proxy (`bleak`), SmallGoGo commands, background controller, Home Assistant MQTT bridge (`paho-mqtt`) |
| `lumen/settings.py` | Settings and presets (`~/.config/lumen`) |
| `lumen/setup-virtual-camera.sh` | One-time v4l2loopback setup (run as root) |
| `lumen/models/` | MediaPipe face detection and selfie segmentation models |

Run from a checkout with `./run.sh` (or `./run.sh --background`).

## Contributing

Issues and pull requests are welcome. Lumen is a small, plain Python codebase with no build step.
Please describe your distribution, desktop and webcam when reporting a problem.

## Licence

Lumen is released under the [MIT License](LICENSE). The bundled MediaPipe models are © Google LLC
under the Apache License 2.0; see [NOTICE](NOTICE) for details and third-party credits.
