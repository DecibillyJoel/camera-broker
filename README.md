# camera-broker

Share one AVerMedia C200 camera between several Linux applications at once.

## What it does

The AVerMedia C200, also sold as the Anker PowerConf C200, is a USB camera. Most
applications open the camera directly, so only one application can use it at a
time. camera-broker adds a virtual camera instead. Applications open the virtual
camera. The broker opens the real camera only while an application is streaming,
and it releases the camera when the last stream stops.

- Virtual camera `/dev/camera-broker`, named `Camera Broker C200`.
- Up to 16 applications at the same time, each with its own format and frame rate.
- Camera settings persist across restarts.
- The real camera stays closed when nothing is streaming.

This is experimental software. Read [Limitations](#limitations) first.

## Requirements

- Arch Linux or CachyOS.
- An AVerMedia C200 camera, USB ID `291a:3369`.
- Kernel headers that match the running kernel. DKMS builds the module.
- Python 3, GStreamer, WirePlumber, and a desktop that reads V4L2 cameras.

## Install

### 1. Add the package repository

The repository is signed. Trust the key once:

```sh
curl -fsSL https://decibillyjoel.github.io/camera-broker/pacman-key.asc -o /tmp/camera-broker.asc
sudo pacman-key --add /tmp/camera-broker.asc
sudo pacman-key --lsign-key 69A1DDC9B4818C083C94F08CB5112952FAC2A41E
```

Add the repository to `/etc/pacman.conf`:

```ini
[camera-broker]
SigLevel = Required DatabaseOptional
Server = https://decibillyjoel.github.io/camera-broker/x86_64
```

### 2. Install the package

```sh
sudo pacman -Syu camera-broker
```

The package builds the `camera_broker_video` kernel module through DKMS. It does
not load the module, enable the service, or write to `/etc`. The policy files
wait in `/usr/share/camera-broker/staged/`.

### 3. Save a camera preset

camera-broker applies a cameractrls preset every time capture starts. Save your
preset first:

```sh
sudo install -Dm644 ~/.config/hu.irl.cameractrls/<your-camera>.ini /etc/camera-broker/initial-preset.ini
```

Use any preset you like. Export one from `cameractrls` if you have none.

### 4. Deploy the system policy

Check the plan first. This step needs no root:

```sh
sudo /usr/bin/python3 -B /usr/lib/camera-broker/deploy.py --stage --dry-run
```

Stage the files and the preset:

```sh
sudo /usr/bin/python3 -B /usr/lib/camera-broker/deploy.py --stage \
  --import-preset /etc/camera-broker/initial-preset.ini
```

Activate the policy. The three flags are your own confirmation that you accept
experimental software, that you tested the camera, and that no application holds
the camera:

```sh
sudo /usr/bin/python3 -B /usr/lib/camera-broker/deploy.py --activate \
  --accept-experimental-risk --live-tests-passed --session-quiesced
```

Activation creates the `camera-broker` account, places the udev rule, the
WirePlumber fragment and the service unit, and copies the preset. It does not
load the module and does not start the service.

### 5. Load the module and start the service

```sh
sudo modprobe camera_broker_video devices=1 card_label="Camera Broker C200" exclusive_caps=0
sudo systemctl daemon-reload
sudo systemctl enable --now camera-broker.service
```

The kernel picks the device number, so the node name changes per machine. The
udev rule adds the fixed name `/dev/camera-broker`. Use that name everywhere.

Replug the camera once after the first activation, so udev applies the new
permissions.

## Configure

Edit `/etc/camera-broker/config.toml`:

| Key | Meaning | Default |
| --- | --- | --- |
| `physical_device` | The real camera node. `"auto"` picks the single by-id capture node. | `"auto"` |
| `virtual_device` | The virtual camera path. | `/dev/camera-broker` |
| `control_device` | The private control endpoint. | `/dev/camera-broker-control` |
| `initial_preset` | The preset that applies at each capture start. | `/etc/camera-broker/initial-preset.ini` |
| `state_file` | Where saved camera settings live. | `/var/lib/camera-broker/settings.json` |
| `width`, `height` | Source resolution. | `2560`, `1440` |
| `fps` | Requested source frame rate. | `30` |
| `enforce_seconds` | How often the broker re-checks the camera state. | `2.0` |
| `persist_writes_before_replay` | Keep control writes from a client that has not started a stream yet. By default the broker rolls back these writes at the client's first stream start, because a capture application resets every control to its default before its first frame. | `false` |

Restart the service after a change:

```sh
sudo systemctl restart camera-broker.service
```

## Use

Open any application that reads a camera. Pick **Camera Broker C200**. The broker
opens the real camera at that moment.

Each application negotiates its own stream:

- Formats: MJPG or YUYV.
- Size: 160×120 up to 2560×1440, even numbers only.
- Listed sizes: a fixed list of 14 sizes from 160×120 to 2560×1440.
- Frame rate: 1 to 30. A requested rate is a cap, not a promise.
- Chromium ignores range-only sizes. The fixed list keeps the camera visible in
  Electron apps such as Discord and Vesktop.
- Scaling keeps the aspect ratio and adds letterbox bars.

Camera controls are shared. When one application changes brightness or exposure,
every application sees the new value. Changes you make on purpose are saved and
replayed at the next capture start.

A client is armed when it opens the device, and disarmed at its first stream
start. The broker applies and saves control writes from an armed client right
away, so cameractrls and other control panels work without a stream, including
writes to default values. When that client starts streaming, the broker rolls
back its pre-stream writes and replays the saved settings. A reset from Chromium
therefore cannot leave the preset in another control panel. A write from a
client that already streams is applied and saved.

Check the service:

```sh
systemctl status camera-broker.service
journalctl -u camera-broker.service -n 50
```

## Uninstall

Stop the service and restore the original system files:

```sh
sudo systemctl disable --now camera-broker.service
sudo /usr/bin/python3 -B /usr/lib/camera-broker/deploy.py --rollback
```

Close every application that uses the camera, then unload the module:

```sh
sudo modprobe -r camera_broker_video
```

Remove the package:

```sh
sudo pacman -R camera-broker
```

`--rollback` keeps the backup, the account, the preset and the saved settings.
Remove them by hand when you no longer need them:

```sh
sudo rm -rf /var/lib/camera-broker /var/lib/camera-broker-deployment /etc/camera-broker
```

Do not force-unload the module while an application holds it. Reboot instead.

## Limitations

- **Frame rate.** The camera sends 2560×1440 MJPEG. Direct capture measured about
  14 FPS, the broker about 13 FPS, and up to 24 FPS after moving the camera to a
  better USB port. A powered hub or a free root port helps.
- **One camera.** The broker handles one C200. A host with two cameras of the same
  model needs the udev rules and the WirePlumber fragment changed to match the
  serial number.
- **Capture only.** The virtual camera never accepts writes or output streams.
- **Memory.** The driver holds at most 16 clients, 32 buffers per client,
  256 MiB per client and 512 MiB in total. A large client count at full
  resolution hits those caps.
- **Controls are shared.** There is no per-application control state.
- **Experimental.** The module and the broker are new code. Keep the backup
  directory until you are sure the setup works.

## Troubleshooting

**`/dev/camera-broker` is missing.** The module is not loaded, or udev has not
run the rule. Run the `modprobe` command from step 5 and check `journalctl -k`.
Check the real node with `v4l2-ctl --list-devices`.

**The service stops at start.** The service waits for the preset and for both
device nodes. Check that `/etc/camera-broker/initial-preset.ini` exists and that
`/dev/camera-broker` and `/dev/camera-broker-control` are present.

**The camera does not appear in an application.** WirePlumber may still list the
real camera. Check with `pw-dump | grep -i v4l2`. Restart your session after the
first activation.

**The service reports a physical-device error.** The udev rule gives the real
camera to the `camera-broker` group only. Unplug and replug the camera after
activation. Do not add your own account to the `camera-broker` group.

## License

GPL-2.0-or-later. See `LICENSE`. The driver is a fork of v4l2loopback. Its own
GPL-2.0 license and notices are in `driver/upstream/`.
