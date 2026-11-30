# Spade for OBS

Use an Axel Glade Spade Wi-Fi camera as a local OBS video source. The relay reassembles the camera's JPEG stream, levels the image from its accelerometer, and adds an optional overlay with estimated battery charge, charging status, and video diagnostics.

## Setup

You need Python 3.10 or later, OBS Studio with **Browser Source** support, and a Spade that uses the `192.168.10.123` Wi-Fi protocol. The reference setup was tested on a Mac with OBS Studio 33.

1. Clone this repository and install the dependency.

   ```sh
   git clone https://github.com/wrgrant/spade-obs.git
   cd spade-obs
   python3 -m venv .venv
   .venv/bin/python -m pip install -r requirements.txt
   ```

   On Windows, use `py -m venv .venv` and replace `.venv/bin/python` with `.venv\Scripts\python.exe`.

2. Turn on the Spade and join its Wi-Fi from the computer running OBS. If the computer also has Ethernet, it can keep that connection for internet access.
3. Run `.venv/bin/python spade_relay.py`. Leave the terminal open while using the camera. Press **Ctrl+C** to stop the relay.
4. In OBS, choose **Scene Collection → Import** and import [Spade.json](Spade.json). Select the **Spade** collection. The layout uses a 1920×1080 base canvas.

The **Spade Diagnostics** source is included in recordings while visible. Toggle its eye icon in OBS to hide it. On macOS, once the collection is imported, adding `--obs` to the relay command opens OBS. If OBS is already open, select the **Spade** collection from its menu.

## Add the sources to an existing scene

| OBS source | Settings |
| --- | --- |
| **Media Source** | Turn off **Local File**. Set **Input** to `http://127.0.0.1:45100/stream`, **Input Format** to `mpjpeg`, and **Network Buffering** to 0 MB. Use `/raw` for the original full-frame camera feed. |
| **Browser Source** | Set **URL** to `http://127.0.0.1:45100/overlay`, **Width** to 352, and **Height** to 336. Position it above the video in Sources. |

## What the diagnostics mean

- Battery percentage is estimated from measured voltage. The overlay also shows voltage and the camera's charging flag.
- The overlay reports native input FPS and partial JPEGs. The leveled preview adds a 100 ms buffer and presents 25 frames per second to OBS, repeating a frame when a new one is late.
- Use `http://127.0.0.1:45100/status` to read the underlying JSON. Data and video are served on the local computer.
- The tested Spade acknowledged PWM light commands and reported the requested values back, including 0% and 10%. Its LEDs showed no visible brightness change. The `pwm` field in `/status` reports the device's setting.

See [Architecture](ARCHITECTURE.md) for the data flow. The device protocol was documented by Sean Pesce in [Spade-Web-Viewer](https://github.com/SeanPesce/Spade-Web-Viewer).

Licensed under [GPL-2.0-only](LICENSE).
