#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-2.0-only
"""Relay a Spade's UDP JPEG frames to OBS as local multipart MJPEG."""

import argparse
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from io import BytesIO
from ipaddress import IPv4Address, IPv4Network
import json
import math
from pathlib import Path
import secrets
import signal
import socket
import struct
import subprocess
import sys
from threading import Condition, Thread
import time

from PIL import Image, ImageDraw

CAMERA = ("192.168.10.123", 8030)
CONTROL = (CAMERA[0], 50000)
LISTEN = ("127.0.0.1", 45100)
URL = f"http://{LISTEN[0]}:{LISTEN[1]}/stream"

# Wire format: https://github.com/SeanPesce/Spade-Web-Viewer/blob/0e2e6608/spade_msg.py
CHUNK = struct.Struct("<HH4xI13xI4xHHH12x")
CONTROL_PACKET = struct.Struct("<HHIIIQ")
START = struct.pack("<HH20x", 0x9999, 1)
STOP = struct.pack("<HH20x", 0x9999, 2)
BOUNDARY = "spade-frame"
# FFmpeg's multipart JPEG demuxer gives each frame a 1/25 s timestamp.
FRAME_INTERVAL = 1 / 25
PLAYOUT_DELAY = 0.10
STALE_AFTER = 0.50
OVERLAY = Path(__file__).with_name("spade_overlay.html")


def estimate_battery_percent(millivolts):
    if not millivolts:
        return None
    # The Spade Android client uses this voltage curve for the M9/X7 model family.
    curve = ((3390, 1), (3450, 10), (3520, 20), (3750, 50), (4080, 100))
    if millivolts <= curve[0][0]:
        return curve[0][1]
    for (low_mv, low_percent), (high_mv, high_percent) in zip(curve, curve[1:]):
        if millivolts <= high_mv:
            fraction = (millivolts - low_mv) / (high_mv - low_mv)
            return round(low_percent + fraction * (high_percent - low_percent))
    return curve[-1][1]


def connect_camera(sock, address):
    sock.connect(address)
    network = IPv4Network(f"{address[0]}/24", strict=False)
    if IPv4Address(sock.getsockname()[0]) not in network:
        raise OSError("This computer is not on the Spade network")


def read_device_status():
    readings = {}
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as control:
        connect_camera(control, CONTROL)
        control.settimeout(0.35)
        for name, opcode in (("version", 0x1002), ("battery", 0x1017), ("pwm", 0x1015)):
            for _ in range(2):
                sequence = secrets.randbits(32)
                try:
                    control.send(CONTROL_PACKET.pack(0x9999, opcode, sequence, 0, 0, 0))
                    response = control.recv(1024)
                except OSError:
                    continue
                if len(response) >= CONTROL_PACKET.size:
                    magic, command, index, value, _, _ = CONTROL_PACKET.unpack_from(response)
                    if (magic, command, index) == (0x9999, opcode, sequence):
                        readings[name] = value
                        break
    battery = readings.get("battery")
    millivolts = None if battery is None else battery & 0xffff
    return {
        "firmware_version_code": readings.get("version"),
        "pwm": readings.get("pwm"),
        "battery_mv": millivolts,
        "battery_percent_estimate": estimate_battery_percent(millivolts),
        # The Android client interprets bit 0 of the upper battery word as charging.
        "charging": None if battery is None else bool(battery & 0x10000),
    }


def unpack_acceleration(value):
    return tuple(((value >> shift) + 512) % 1024 - 512 for shift in (20, 10, 0))


def read_frames(camera_socket, note_incomplete):
    pending = {}
    while True:
        packet = camera_socket.recv(65535)
        if len(packet) < CHUNK.size:
            continue
        magic, kind, acceleration, frame_id, part, last, length = CHUNK.unpack_from(packet)
        if (magic, kind) != (0x9999, 3) or not 1 <= part <= 128:
            continue
        if last not in (0, part) or not 0 < length <= len(packet) - CHUNK.size:
            continue

        if frame_id not in pending and len(pending) >= 4:
            del pending[next(iter(pending))]
            note_incomplete()
        chunks, total = pending.get(frame_id, ({}, 0))
        chunks[part] = packet[CHUNK.size:CHUNK.size + length]
        total = last or total
        pending[frame_id] = (chunks, total)
        if total and len(chunks) >= total and all(i in chunks for i in range(1, total + 1)):
            del pending[frame_id]
            jpeg = b"".join(chunks[i] for i in range(1, total + 1))
            end = jpeg.rfind(b"\xff\xd9")
            if jpeg.startswith(b"\xff\xd8\xff") and end > 0:
                # The tested camera appends five bytes after the JPEG end marker.
                yield jpeg[:end + 2], acceleration, frame_id


class LevelView:
    def __init__(self):
        self.angle = None
        self.mask = None
        self.background = None

    def render(self, jpeg, acceleration):
        # Y and Z are signed 10-bit readings in the plane of the image.
        _, y, z = acceleration
        if math.hypot(y, z) >= 64:
            angle = math.degrees(math.atan2(y, z))
            if self.angle is None:
                self.angle = angle
            else:
                delta = math.remainder(angle - self.angle, 360)
                if abs(delta) >= 1:
                    self.angle = math.remainder(self.angle + delta * 0.45, 360)
        # Near vertical there is too little transverse gravity to measure roll.
        with Image.open(BytesIO(jpeg)) as source:
            frame = source.convert("RGB")
        if self.mask is None or self.mask.size != frame.size:
            width, height = frame.size
            diameter = min(width, height)
            left = (width - diameter) // 2
            top = (height - diameter) // 2
            self.mask = Image.new("L", frame.size)
            ImageDraw.Draw(self.mask).ellipse(
                (left, top, left + diameter - 1, top + diameter - 1), fill=255
            )
            self.background = Image.new("RGB", frame.size)
        rotated = frame.rotate(-(self.angle or 0), resample=Image.Resampling.BICUBIC)
        output = Image.composite(rotated, self.background, self.mask)
        buffer = BytesIO()
        output.save(buffer, format="JPEG", quality=90)
        return buffer.getvalue()


class CameraFeed:
    def __init__(self):
        self.changed = Condition()
        self.viewers = 0
        self.number = 0
        self.recent = deque(maxlen=12)
        self.raw = b""
        self.stopping = False
        self.input_times = deque(maxlen=128)
        self.incomplete_frames = 0
        self.input_timeouts = 0
        self.last_frame = None

    def note_incomplete(self):
        with self.changed:
            self.incomplete_frames += 1

    def status(self):
        with self.changed:
            now = time.monotonic()
            times = [timestamp for timestamp in self.input_times if now - timestamp <= 5]
            gaps = [b - a for a, b in zip(times, times[1:])]
            age = now - self.input_times[-1] if self.input_times else None
            state = "idle"
            if self.viewers:
                state = "live" if age is not None and age <= STALE_AFTER else "waiting"
            return {
                "state": state,
                "viewers": self.viewers,
                "frames_received": self.number,
                "incomplete_frames": self.incomplete_frames,
                "input_timeouts": self.input_timeouts,
                "input_fps": round(len(gaps) / sum(gaps), 1) if gaps else None,
                "largest_input_gap_ms": round(1000 * max(gaps), 1) if gaps else None,
                "last_frame_age_ms": round(1000 * age, 1) if age is not None else None,
                **(self.last_frame or {}),
            }

    def run(self):
        while True:
            with self.changed:
                self.changed.wait_for(lambda: self.stopping or self.viewers)
                if self.stopping:
                    return
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as camera_socket:
                    camera_socket.settimeout(2)
                    connect_camera(camera_socket, CAMERA)
                    camera_socket.send(START)
                    try:
                        level = LevelView()
                        for jpeg, packed_acceleration, frame_id in read_frames(camera_socket, self.note_incomplete):
                            with self.changed:
                                if not self.viewers or self.stopping:
                                    break
                            timestamp = time.monotonic()
                            acceleration = unpack_acceleration(packed_acceleration)
                            try:
                                leveled = level.render(jpeg, acceleration)
                            except OSError:
                                continue  # A damaged JPEG can be replaced by the next frame.
                            with self.changed:
                                self.number += 1
                                self.input_times.append(timestamp)
                                self.last_frame = {
                                    "camera_frame_id": frame_id,
                                    "resolution": level.mask.size,
                                    "acceleration_raw": acceleration,
                                    "roll_deg": round(level.angle, 1) if level.angle is not None else None,
                                }
                                self.recent.append((time.monotonic(), leveled))
                                self.raw = jpeg
                                self.changed.notify_all()
                    finally:
                        try:
                            camera_socket.send(STOP)
                        except OSError:
                            pass  # A disconnected camera cannot receive the stop request.
            except OSError as error:
                with self.changed:
                    if isinstance(error, TimeoutError) and self.viewers and not self.stopping:
                        self.input_timeouts += 1
                    self.changed.wait_for(lambda: self.stopping or not self.viewers, timeout=1)

    def raw_frames(self):
        with self.changed:
            number = self.number
        while True:
            with self.changed:
                ready = self.changed.wait_for(
                    lambda: self.stopping or self.number != number, timeout=8
                )
                if not ready or self.stopping:
                    return
                number, jpeg = self.number, self.raw
            yield jpeg

    def paced_frames(self):
        with self.changed:
            number = self.number
            ready = self.changed.wait_for(
                lambda: self.stopping or self.number != number, timeout=8
            )
            if not ready or self.stopping:
                return
            next_frame = self.recent[-1][0] + PLAYOUT_DELAY
        while True:
            with self.changed:
                stopped = self.changed.wait_for(
                    lambda: self.stopping, timeout=max(0, next_frame - time.monotonic())
                )
                if stopped or time.monotonic() - self.recent[-1][0] > STALE_AFTER:
                    return
                # A short look-ahead lets the nearest frame fill each playback slot.
                presentation_time = next_frame - PLAYOUT_DELAY
                _, jpeg = min(self.recent, key=lambda frame: abs(frame[0] - presentation_time))
            yield jpeg
            next_frame += FRAME_INTERVAL
            now = time.monotonic()
            if next_frame < now:
                next_frame = now + FRAME_INTERVAL


class StreamHandler(BaseHTTPRequestHandler):
    def setup(self):
        self.request.settimeout(5)
        super().setup()

    def log_request(self, code="-", size="-"):
        if self.path != "/status" or code != 200:
            super().log_request(code, size)

    def send_document(self, content_type, body):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except OSError:
            pass  # The browser can close while the camera is responding.

    def do_GET(self):
        feed = self.server.feed
        if self.path == "/overlay":
            try:
                body = OVERLAY.read_bytes()
            except OSError:
                self.send_error(503, "The Spade overlay file is unavailable")
                return
            self.send_document("text/html; charset=utf-8", body)
            return
        if self.path == "/status":
            try:
                device = read_device_status()
            except OSError:
                device = None
            body = json.dumps({"device": device, "stream": feed.status()}, indent=2).encode() + b"\n"
            self.send_document("application/json", body)
            return
        if self.path not in ("/stream", "/raw"):
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Type", f"multipart/x-mixed-replace; boundary={BOUNDARY}")
        self.end_headers()

        with feed.changed:
            feed.viewers += 1
            feed.changed.notify_all()
        try:
            frames = feed.raw_frames() if self.path == "/raw" else feed.paced_frames()
            for jpeg in frames:
                headers = (
                    f"--{BOUNDARY}\r\nContent-Type: image/jpeg\r\n"
                    f"Content-Length: {len(jpeg)}\r\n\r\n"
                ).encode("ascii")
                self.wfile.write(headers + jpeg + b"\r\n")
        except OSError:
            pass  # OBS disconnected or stopped reading.
        finally:
            with feed.changed:
                feed.viewers -= 1
                feed.changed.notify_all()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--obs", action="store_true", help="Open the Spade OBS collection on macOS")
    parser.add_argument("--profile", metavar="NAME", help="OBS profile to select with --obs")
    args = parser.parse_args()
    if args.obs and sys.platform != "darwin":
        parser.error("--obs requires macOS; start OBS separately on this platform")
    if args.profile and not args.obs:
        parser.error("--profile requires --obs")

    def stop(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, stop)
    feed = CameraFeed()
    try:
        server = ThreadingHTTPServer(LISTEN, StreamHandler)
    except OSError as error:
        parser.exit(1, f"Could not start the Spade relay at {URL}: {error}\n")

    with server:
        server.feed = feed
        reader = Thread(target=feed.run, daemon=True)
        reader.start()
        try:
            print(f"Spade relay listening at {URL}. Press Control-C to stop.", flush=True)
            if args.obs:
                command = ["open", "-a", "OBS", "--args", "--collection", "Spade"]
                if args.profile:
                    command.extend(["--profile", args.profile])
                subprocess.run(command, check=True)
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            with feed.changed:
                feed.stopping = True
                feed.changed.notify_all()
            reader.join(3)


if __name__ == "__main__":
    main()
