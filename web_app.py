"""
web_app.py
----------
Web application for RiceTrack (Raspberry Pi 4B + ESP32 + Pi Camera Module v2.1).
Exposes the complete 5-tab RiceTrack experience (Rover Control, Field Map,
Records, Validation, Standards) over HTTP / REST using FastAPI.
"""

from contextlib import asynccontextmanager
import base64
import csv
from datetime import datetime
import io
import os
from pathlib import Path
import threading
import time

import cv2
from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel
import numpy as np
from PySide6.QtCore import Qt
import uvicorn

from common import (
    LCC_PANELS, STANDARDS, default_lcc_panels, healthy_hue_span, lcc_bands,
)
import database
import pdf_manuals
import rover_sync
from esp32_hardware import (
    PINS,
    ESP32BTS7960Motors,
    ESP32Camera,
    ESP32MPU6050,
    ESP32NEO6MGPS,
)
from dataclasses import replace as dc_replace
from vision import (
    CAMERA_VFOV_DEG, HeightResult, LccCalibrationError, NoVegetationDetected, calibrate_lcc,
    encode_thumbnail, estimate_canopy_height, evaluate, overlay_mask,
)

BASE_DIR = Path(__file__).resolve().parent
TEMPLATE_PATH = BASE_DIR / "templates" / "index.html"


# ---------------------------------------------------------------------------
# Automatic crop survey calibration.
#
# The run is open-loop on distance (the rover has no wheel encoders), so metres
# are converted to drive seconds with sec_per_meter from common.STANDARDS.
# Turns are closed-loop on MPU-6050 yaw when the IMU answers and fall back to
# these nominal times when it does not. The same numbers drive the estimate the
# Control tab shows before a run starts.
# ---------------------------------------------------------------------------
SURVEY_SEC_PER_90DEG = 2.0      # nominal time for one 90 degree turn
SURVEY_CAPTURE_DWELL_S = 3.0    # settle + capture + evaluate + save
SURVEY_SETTLE_S = 0.4           # pause after every motion so the frame is still
TURN_NEAR_DEG = 3.0             # within this of the target, let the ESP32 finish the turn
TURN_STILL_DEG = 0.3            # yaw change that still counts as "holding still"
TURN_STILL_S = 0.3              # ...for this long = turn finished
TURN_SETTLE_MAX_S = 1.5         # never wait longer than this for the turn to settle
SURVEY_MAX_CAPTURES = 30
SURVEY_MAX_DISTANCE_M = 50.0

# Stop a held manual drive command if the operator's page has not asked for
# telemetry for this long. The page polls every 0.5 s.
CLIENT_TIMEOUT_S = 2.5

# The ESP32 sends readings several times a second. After this long without any,
# the last tilt, heading and position no longer count as current.
ESP32_SILENT_S = 3.0


def _frame_to_data_url(img_bgr: np.ndarray, quality: int = 88) -> str:
    ok, buf = cv2.imencode(".jpg", img_bgr, [cv2.IMWRITE_JPEG_QUALITY, quality])
    if not ok:
        return ""
    b64 = base64.b64encode(buf.tobytes()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _format_date_short(iso_str: str) -> str:
    try:
        return datetime.fromisoformat(iso_str).strftime("%b %d, %H:%M")
    except (TypeError, ValueError):
        return iso_str or "--"


def _format_date_full(iso_str: str) -> str:
    try:
        return datetime.fromisoformat(iso_str).strftime("%B %d, %Y · %H:%M")
    except (TypeError, ValueError):
        return iso_str or "--"


_HOST_IS_PI: bool | None = None


def host_is_raspberry_pi() -> bool:
    """
    True when this process runs on Raspberry Pi hardware. Read once from the
    device tree (the board never changes while the server is up); a Windows or
    generic-Linux development machine reports False.
    """
    global _HOST_IS_PI
    if _HOST_IS_PI is None:
        model = ""
        for probe in ("/proc/device-tree/model", "/sys/firmware/devicetree/base/model"):
            try:
                with open(probe, "rb") as fh:
                    model = fh.read().decode("ascii", errors="ignore")
                break
            except OSError:
                continue
        if not model:
            try:
                with open("/proc/cpuinfo", "r", encoding="utf-8", errors="ignore") as fh:
                    model = fh.read()
            except OSError:
                model = ""
        _HOST_IS_PI = "raspberry pi" in model.lower()
    return _HOST_IS_PI


class WebHardwareHub:
    """
    Thread-safe hardware & autonomous Train-Drive coordinator for the Web App.
    Operates without requiring a Qt event loop so it runs headlessly on ESP32 or PC.
    """

    def __init__(self):
        self.imu = ESP32MPU6050()
        self.gps = ESP32NEO6MGPS()
        self.motors = ESP32BTS7960Motors()
        self.camera = ESP32Camera(camera_index=0)

        self.roll: float = 0.0
        self.pitch: float = 0.0
        self.yaw: float = 0.0
        self.imu_ok: bool = False
        self.speed: float = 0.0
        self.motor_cmd: str = "stop"

        self.gps_state: str = "none"
        self.lat: float = 15.67170
        self.lon: float = 120.89280
        self.sats: int = 0
        # FR4: a capture's coordinates are the average of the last few fixes,
        # not one reading. Each entry is (monotonic seconds, lat, lon), newest
        # last, and only real fixes are kept. See capture_gps().
        self._gps_fixes: list = []

        # Connect hardware signals to WebHardwareHub state
        # DirectConnection: the readings arrive on the serial thread and this
        # server runs no Qt event loop, so a queued signal is never delivered.
        direct = Qt.ConnectionType.DirectConnection
        self.imu.imu_reading.connect(self._on_imu_reading, direct)
        self.imu.imu_state.connect(self._on_imu_state, direct)
        self.gps.gps_changed.connect(self._on_gps_changed, direct)

        # Automatic crop survey state
        self.survey_active: bool = False
        self.survey_thread: threading.Thread | None = None
        self.survey_state: dict = self._initial_survey_state()
        # Set when the operator takes manual control mid-run, so the worker
        # unwinds without stomping on the command they just gave.
        self._survey_yield_to_manual: bool = False

        self._esp_wifi_imu_ts: float = 0.0
        self._esp_wifi_gps_ts: float = 0.0
        self._serial_imu_ts: float = 0.0   # last IMU reading that came over USB serial
        self._serial_gps_ts: float = 0.0   # last real GPS reading that came over USB serial

        self._running = False
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        # Last time the operator's page asked for telemetry. The page polls
        # twice a second, so a longer gap means the phone is gone (screen off,
        # tab closed, out of Wi-Fi range) and a held drive command must stop.
        self.last_client_poll: float = 0.0
        # Which page is driving, and the number of the last drive command it sent.
        self.drive_client: str = ""
        self._drive_seq: int = 0

        # Ordered Wi-Fi command sender (see _wifi_send)
        self._wifi_cv = threading.Condition()
        self._wifi_next: str | None = None
        self._wifi_thread: threading.Thread | None = None
        self.wifi_cmd_ok: bool | None = None
        self._stop_retry_until: float = 0.0   # see _retry_stop
        self._turn_started: float = 0.0       # see manual_turn

    def _initial_survey_state(self) -> dict:
        return {
            "active": False,
            # idle | driving | turning_to_crop | capturing | turning_back
            # | turning_around | returning | completed | aborted
            "phase": "idle",
            "phase_detail": "Standby — set the survey and press Start",
            "captures_total": 0,
            "captures_done": 0,
            "capture_index": 0,
            "distance_m": 0.0,
            "side": "left",
            "total_distance_m": 0.0,
            "distance_done_m": 0.0,
            "est_total_s": 0.0,
            "elapsed_s": 0.0,
            "progress": 0.0,
            "current_yaw": 0.0,
            "last_capture_id": None,
            "record_ids": [],
            "start_gps": None,
        }

    def _on_imu_reading(self, roll: float, pitch: float, *args):
        # Do not let disconnected serial simulation overwrite live ESP32 Wi-Fi IMU telemetry
        if not self.imu._bridge.connected and (time.monotonic() - self._esp_wifi_imu_ts) < 2.5:
            return
        if self.imu._bridge.connected:
            self._serial_imu_ts = time.monotonic()
        self.roll = float(roll)
        self.pitch = float(pitch)
        self.yaw = round(self.imu.yaw, 1)
        self._check_tilt_cutoff()

    def _check_tilt_cutoff(self):
        """Stop any automatic driving when the rover tilts past the limit.
        Runs for IMU readings from USB serial and from the ESP32's Wi-Fi."""
        tilt_limit = float(STANDARDS.get("tilt", 15))
        tilt = max(abs(self.roll), abs(self.pitch))
        if self.survey_active and tilt > tilt_limit:
            self.stop_auto_survey(f"tilt {tilt:.0f}° is above the {tilt_limit:.0f}° limit")

    def _on_imu_state(self, ok: bool):
        if not ok and (time.monotonic() - self._esp_wifi_imu_ts) < 2.5:
            return
        self.imu_ok = bool(ok)
        if not ok:
            self.roll = 0.0
            self.pitch = 0.0

    def _on_gps_changed(self, state: str, lat: float, lon: float, sats: int):
        if state != "none":
            self._serial_gps_ts = time.monotonic()
        if state == "none" and (time.monotonic() - self._esp_wifi_gps_ts) < 5.0:
            return
        self.gps_state = state
        if state == "fix":
            self.lat = float(lat)
            self.lon = float(lon)
            self._note_gps_fix(self.lat, self.lon)
        self.sats = int(sats or 0)

    def _note_gps_fix(self, lat: float, lon: float):
        """Keep the recent fixes used to average a capture's coordinates (FR4).

        The NEO-6M reports about once a second but the app reads it more often,
        so a reading is only kept once per second. The list is trimmed to the
        largest sampling interval the Settings allow.
        """
        now = time.monotonic()
        if self._gps_fixes and (now - self._gps_fixes[-1][0]) < 1.0:
            return
        self._gps_fixes.append((now, float(lat), float(lon)))
        del self._gps_fixes[:-30]

    def capture_gps(self) -> tuple:
        """(coordinate text, how many readings were averaged) for one capture.

        FR4 asks for a set sampling interval of consecutive readings averaged
        into a single fix. The interval is the "gps_n" setting (5 by default).
        Readings older than gps_n seconds are ignored so a capture is never
        geotagged from a position the rover has already driven away from.
        Returns ("", 0) when there is no fix, so a record is never saved with a
        made-up position.
        """
        if self.gps_state != "fix":
            return "", 0
        n = max(1, int(STANDARDS.get("gps_n", 5)))
        now = time.monotonic()
        recent = [f for f in self._gps_fixes[-n:] if (now - f[0]) <= n + 2.0]
        if not recent:
            return "", 0        # the last fix is old: the rover may have moved since
        lat = sum(f[1] for f in recent) / len(recent)
        lon = sum(f[2] for f in recent) / len(recent)
        return f"{lat:.5f}, {lon:.5f}", len(recent)

    def start(self):
        if self._running:
            return
        self._running = True
        self.imu.start()
        self.gps.start()
        self.camera.start()
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def stop(self):
        self._running = False
        self.stop_auto_survey("server shutting down")
        self._send_esp32_cmd("stop")
        self.camera.stop()
        self.imu.stop()
        self.gps.stop()

    def execute_drive(self, cmd: str, client: str = "", seq: int = 0):
        norm = (cmd or "stop").lower().strip()
        with self._lock:
            # On weak Wi-Fi a page's "forward" can arrive after the "stop" that
            # followed it. The page numbers its commands, so ignore the older one.
            if client:
                if client == self.drive_client and seq <= self._drive_seq:
                    return
                if client == self.drive_client or norm in ("forward", "backward", "left", "right"):
                    self.drive_client, self._drive_seq = client, seq
                    self.last_client_poll = time.monotonic()
            elif norm != "stop":
                self.drive_client, self._drive_seq = "", 0      # a page that sends no ID
            # Any manual command takes the rover off an automatic survey. The
            # flags are cleared inline because self._lock is not reentrant and
            # stop_auto_survey() would try to take it again.
            if self.survey_active:
                self.survey_active = False
                self._survey_yield_to_manual = True
                self.survey_state["active"] = False
                self.survey_state["phase"] = "aborted"
                self.survey_state["phase_detail"] = (
                    "Survey stopped: manual control taken from the drive pad"
                )

            if norm not in ("forward", "backward", "left", "right"):
                norm = "stop"
            # Over USB the ESP32 ignores a drive command until a turn has ended,
            # so end the turn first.
            if norm != "stop" and self.motor_cmd.startswith("turn_"):
                self.motors.stop()
            self._send_esp32_cmd(norm)
            self.motor_cmd = norm
            self.speed = self._drive_speed(norm)

    def _auto_sample_frame_if_available(self) -> str | None:
        frame = self.camera.capture_still()
        if frame is None:
            return None
        info = _capture_info()
        try:
            res = evaluate(frame)
            rec = {
                "avg_hue": res.median_hue,
                "leaf_report": res.tone,
                "image": encode_thumbnail(frame),
                "raw_bgr": frame,
                "seg_bgr": overlay_mask(frame, res.mask),
                "lab_l": res.lab_l,
                "lab_a": res.lab_a,
                "lab_b": res.lab_b,
                "hue_method": "median",
                "segmentation_v_min": 12,
                # Same rule as a manual capture: only a real GPS fix is
                # stored, averaged over the last gps_n readings (FR4).
                "gps": info["gps"][0],
                "captured_at": info["captured_at"],
            }
            # The rover has just turned to face the crop, so this is a live capture.
            rec.update(_measurement_fields(res, _measure_height(res.mask, live=True,
                                                                 tilt=info["tilt"])))
            rec_id = database.insert_record(rec)
            return rec_id
        except Exception:
            return None

    # ------------------------------------------------- automatic crop survey
    @staticmethod
    def survey_estimate(captures: int, distance_m: float) -> dict:
        """Break a planned survey down into distance and seconds.

        The Control tab shows this before the operator presses Start, and the
        worker uses total_s as the denominator for its progress bar.
        """
        captures = max(0, int(captures))
        distance_m = max(0.0, float(distance_m))
        sec_per_m = float(STANDARDS.get("sec_per_meter", 3.0))

        forward_m = captures * distance_m
        drive_s = forward_m * sec_per_m
        return_s = forward_m * sec_per_m
        # Two 90 degree turns per capture (onto the crop and back onto the row)
        # plus the 180 degree turn-around at the end, which is run as two 90s.
        turn_s = (2 * captures + 2) * SURVEY_SEC_PER_90DEG
        capture_s = captures * SURVEY_CAPTURE_DWELL_S

        return {
            "captures": captures,
            "distance_m": round(distance_m, 2),
            "forward_distance_m": round(forward_m, 2),
            "total_distance_m": round(forward_m * 2, 2),
            "drive_s": round(drive_s, 1),
            "return_s": round(return_s, 1),
            "turn_s": round(turn_s, 1),
            "capture_s": round(capture_s, 1),
            "total_s": round(drive_s + return_s + turn_s + capture_s, 1),
            "sec_per_meter": sec_per_m,
            "sec_per_90deg": SURVEY_SEC_PER_90DEG,
            "capture_dwell_s": SURVEY_CAPTURE_DWELL_S,
            "max_captures": SURVEY_MAX_CAPTURES,
            "max_distance_m": SURVEY_MAX_DISTANCE_M,
        }

    def start_auto_survey(self, captures, distance_m, side: str) -> dict:
        try:
            captures = int(captures)
            distance_m = float(distance_m)
        except (TypeError, ValueError):
            return {"ok": False, "error": "Captures and distance must be numbers."}

        side = str(side or "left").lower().strip()
        if side not in ("left", "right"):
            return {"ok": False, "error": "Crop location must be left or right."}
        if not 1 <= captures <= SURVEY_MAX_CAPTURES:
            return {"ok": False,
                    "error": f"Number of captures must be between 1 and {SURVEY_MAX_CAPTURES}."}
        if not 0.5 <= distance_m <= SURVEY_MAX_DISTANCE_M:
            return {"ok": False,
                    "error": "Distance between captures must be between 0.5 and "
                             f"{SURVEY_MAX_DISTANCE_M:g} m."}

        tilt_limit = float(STANDARDS.get("tilt", 15))
        if self.imu_ok and max(abs(self.roll), abs(self.pitch)) > tilt_limit:
            return {"ok": False,
                    "error": f"Rover is tilted past {tilt_limit:.0f}°. Level it before starting."}

        with self._lock:
            if self.survey_active:
                return {"ok": False, "error": "A survey is already running."}
            est = self.survey_estimate(captures, distance_m)
            st = self._initial_survey_state()
            st.update({
                "active": True,
                "phase": "driving",
                "phase_detail": (
                    f"Starting survey · {captures} captures, {distance_m:g} m apart, "
                    f"crop on the {side}"
                ),
                "captures_total": captures,
                "distance_m": distance_m,
                "side": side,
                "total_distance_m": est["forward_distance_m"],
                "est_total_s": est["total_s"],
                "start_gps": (f"{self.lat:.5f}, {self.lon:.5f}"
                              if self.gps_state == "fix" else None),
            })
            self.survey_state = st
            self.survey_active = True
            self._survey_yield_to_manual = False
            self.survey_thread = threading.Thread(
                target=self._survey_worker,
                args=(captures, distance_m, side),
                daemon=True,
            )
            self.survey_thread.start()

        return {"ok": True, "estimate": est}

    def stop_auto_survey(self, reason: str = "stopped by the operator") -> dict:
        """Abort the run and cut the motors before answering the caller.

        The flag is cleared first so the worker cannot issue another motion
        command, then the stop goes out over both the serial bridge and the
        Wi-Fi failover, so movement ends whichever link the ESP32 is on.
        """
        with self._lock:
            if not self.survey_active:
                return {"ok": True, "active": False}
            self.survey_active = False
            self._survey_yield_to_manual = False
            self.survey_state["active"] = False
            self.survey_state["phase"] = "aborted"
            self.survey_state["phase_detail"] = f"Survey stopped: {reason}"
            self._send_esp32_cmd("stop")
            self.motor_cmd = "stop"
            self.speed = 0.0
            return {"ok": True, "active": False, "reason": reason}

    def get_survey_status(self) -> dict:
        st = dict(self.survey_state)
        st["active"] = self.survey_active
        return st

    def _survey_set(self, **fields):
        self.survey_state.update(fields)

    def _survey_halt(self):
        """Stop the motors unless the operator has just taken manual control."""
        if self._survey_yield_to_manual:
            return
        self._send_esp32_cmd("stop")
        self.motor_cmd = "stop"
        self.speed = 0.0

    # ---------------------------------------------------------- motor link
    # The ESP32 can be reached two ways: USB serial (JSON lines) and its Wi-Fi
    # access point (http://192.168.4.1/cmd). Every motion command goes through
    # _send_esp32_cmd so manual driving, the survey and abort all behave alike:
    #   - "stop" goes out on BOTH links, so the rover stops whichever one works;
    #   - any other command goes out on ONE link only (serial when the ESP32 is
    #     really answering on it, otherwise Wi-Fi). Sending a 90 degree turn on
    #     both links could make the ESP32 turn twice.
    ESP32_WIFI_URL = "http://192.168.4.1/cmd"

    def serial_link_live(self) -> bool:
        link = self.motors.link_status()
        return bool(link.get("telemetry_ok") and link.get("data_seen") and not link.get("simulating"))

    def _send_esp32_cmd(self, act: str, spd: float | None = None, turn_dir: str | None = None,
                        deg: float | None = None) -> str:
        """Send one motion command. Returns the link used: "serial", "wifi" or "both"."""
        serial_live = self.serial_link_live()
        if act == "stop":
            self.motors.stop()                 # serial (harmless if not connected)
            self._wifi_send("act=stop")
            return "both"
        if serial_live:
            if act in ("forward", "backward", "left", "right"):
                self.motors.execute(act)
            elif act == "turn_deg" and turn_dir and deg:
                self.motors._current_cmd = f"turn_{turn_dir}"
                self.motors._bridge._send_json({"c": "t", "dir": turn_dir, "deg": deg})
            return "serial"
        q = f"act={act}"
        if spd is not None:
            q += f"&spd={spd}"
        if turn_dir:
            q += f"&dir={turn_dir}"
        if deg is not None:
            q += f"&deg={deg}"
        self._wifi_send(q)
        self.motors._current_cmd = act          # keep the serial de-duplication honest
        return "wifi"

    def _wifi_send(self, query: str):
        """Queue a Wi-Fi command. One sender thread sends them in order; if a
        newer command arrives before an older one went out, only the newer one
        is sent. So a "stop" can never be overtaken by the "forward" before it."""
        with self._wifi_cv:
            self._wifi_next = query
            self._wifi_cv.notify()
            if self._wifi_thread is None or not self._wifi_thread.is_alive():
                self._wifi_thread = threading.Thread(target=self._wifi_worker, daemon=True)
                self._wifi_thread.start()

    def _wifi_worker(self):
        import urllib.request
        while True:
            with self._wifi_cv:
                while self._wifi_next is None:
                    self._wifi_cv.wait()
                query, self._wifi_next = self._wifi_next, None
            try:
                urllib.request.urlopen(f"{self.ESP32_WIFI_URL}?{query}", timeout=0.8).read()
                self.wifi_cmd_ok = True
                self._stop_retry_until = 0.0
            except Exception:
                self.wifi_cmd_ok = False
                self._retry_stop(query)

    def _retry_stop(self, query: str):
        """Send a "stop" that did not get through again, until it does.

        The ESP32 has no timeout of its own, so a stop lost to a short Wi-Fi
        drop would leave the rover driving. A newer command replaces the retry,
        and it is not needed while USB carries the stop.
        """
        now = time.monotonic()
        if query != "act=stop" or self.serial_link_live():
            self._stop_retry_until = 0.0
            return
        # Once the ESP32 has answered over Wi-Fi, never give up: it keeps driving
        # until a stop arrives. The 10 s limit is for a computer with no rover.
        if self._esp_wifi_gps_ts:
            self._stop_retry_until = now + 10.0
        if not self._stop_retry_until:
            self._stop_retry_until = now + 10.0
        if now > self._stop_retry_until:
            self._stop_retry_until = 0.0
            return
        time.sleep(0.2)
        with self._wifi_cv:
            if self._wifi_next is None:
                self._wifi_next = query

    def _stop_turn_after(self, seconds: float):
        """Stop a turn started from the Settings buttons if it is still running.

        The ESP32 ends a turn by gyro angle. If the gyro stops answering, its
        firmware would keep turning, so the Pi sends a stop as a backup.
        """
        cmd, started = self.motor_cmd, self._turn_started

        def _late_stop():
            time.sleep(seconds)
            if (self.motor_cmd == cmd and self._turn_started == started
                    and not self.survey_active):
                self.execute_drive("stop")

        threading.Thread(target=_late_stop, daemon=True).start()

    def manual_turn(self, turn_dir: str, degrees: float) -> dict:
        """One closed-loop turn from the Settings buttons."""
        turn_dir = str(turn_dir or "").lower().strip()
        if turn_dir not in ("left", "right") or not 1.0 < degrees <= 180.0:
            return {"ok": False, "error": "Turn left or right, by 2 to 180 degrees."}
        with self._lock:
            if self.survey_active:
                return {"ok": False, "error": "A survey is running. Abort it first."}
            self._send_esp32_cmd("turn_deg", turn_dir=turn_dir, deg=degrees)
            self.motor_cmd = f"turn_{turn_dir}"
            self._turn_started = time.monotonic()
        nominal_s = (degrees / 90.0) * SURVEY_SEC_PER_90DEG
        self._stop_turn_after(nominal_s * 2.5 if self.imu_ok else nominal_s)
        return {"ok": True}

    def _drive_speed(self, cmd: str) -> float:
        if cmd in ("forward", "backward"):
            return round(PINS.drive_duty * self.motors.MAX_SPEED_MPS, 1)
        if cmd in ("left", "right"):
            return round(PINS.turn_duty * self.motors.MAX_SPEED_MPS, 1)
        return 0.0

    def _survey_drive(self, dist_m: float, detail: str) -> bool:
        """Drive straight for dist_m, timed from sec_per_meter. False if aborted."""
        if not self.survey_active or not self._running:
            return False      # aborted between phases: never start a new move
        sec_per_m = float(STANDARDS.get("sec_per_meter", 3.0))
        target_s = max(0.1, dist_m * sec_per_m)
        base_done = float(self.survey_state.get("distance_done_m", 0.0))

        self._send_esp32_cmd("forward", spd=PINS.drive_duty)
        self.motor_cmd = "forward"
        self.speed = self._drive_speed("forward")

        t0 = time.monotonic()
        while self.survey_active and self._running:
            elapsed = time.monotonic() - t0
            if elapsed >= target_s:
                break
            self._survey_set(
                distance_done_m=round(base_done + dist_m * (elapsed / target_s), 2),
                phase_detail=f"{detail} · {elapsed:.0f}s of {target_s:.0f}s",
            )
            time.sleep(0.1)

        self._survey_halt()
        if self.survey_active:
            self._survey_set(distance_done_m=round(base_done + dist_m, 2))
            time.sleep(SURVEY_SETTLE_S)
        return self.survey_active

    def _execute_turn(self, turn_dir: str, target_degrees: float = 90.0,
                      detail: str = "Turning") -> bool:
        """Rotate in place, closing the loop on MPU-6050 yaw.

        With no IMU the turn falls back to SURVEY_SEC_PER_90DEG timing so a
        survey still completes; the time cap also rescues a stalled turn.
        """
        turn_dir = turn_dir.lower()
        if turn_dir not in ("left", "right"):
            return True
        if not self.survey_active or not self._running:
            return False      # aborted between phases: never start a new turn

        self._send_esp32_cmd("turn_deg", turn_dir=turn_dir, deg=target_degrees)
        self.motor_cmd = f"turn_{turn_dir}"
        self.speed = 0.42

        start_yaw = self.imu.yaw
        nominal_s = (target_degrees / 90.0) * SURVEY_SEC_PER_90DEG
        timeout_s = max(2.0, nominal_s * 2.5)
        t0 = time.monotonic()

        while time.monotonic() - t0 < timeout_s:
            if not self.survey_active or not self._running:
                self._survey_halt()
                return False

            elapsed = time.monotonic() - t0
            if self.imu_ok:
                delta = abs(self.imu.yaw - start_yaw)
                if delta > 180.0:
                    delta = abs(delta - 360.0)
                self._survey_set(
                    current_yaw=round(self.imu.yaw, 1),
                    phase_detail=f"{detail} · {delta:.0f}° of {target_degrees:.0f}°",
                )
                # Close to the target: the ESP32's turn controller brakes and
                # nudges on its own. Wait for the heading to stop changing
                # instead of cutting the motors mid-brake.
                if delta >= target_degrees - TURN_NEAR_DEG:
                    self._wait_turn_settled()
                    break
            else:
                self._survey_set(
                    phase_detail=f"{detail} · {elapsed:.1f}s of {nominal_s:.1f}s (timed, no IMU)",
                )
                if elapsed >= nominal_s:
                    break
            time.sleep(0.04)

        self._survey_halt()
        if self.survey_active:
            time.sleep(SURVEY_SETTLE_S)
        return self.survey_active

    def _wait_turn_settled(self):
        """Wait until the yaw holds still (the ESP32 finished its turn) or a
        short time cap runs out."""
        t_end = time.monotonic() + TURN_SETTLE_MAX_S
        last = self.imu.yaw
        still_since = time.monotonic()
        while time.monotonic() < t_end and self.survey_active and self._running:
            time.sleep(0.05)
            now_yaw = self.imu.yaw
            if abs(now_yaw - last) > TURN_STILL_DEG:
                still_since = time.monotonic()
                last = now_yaw
            elif time.monotonic() - still_since >= TURN_STILL_S:
                return

    def _survey_turn_180(self, turn_dir: str, detail: str) -> bool:
        """Two 90 degree turns. Yaw wraps at 180, so one 180 cannot close the loop."""
        return (self._execute_turn(turn_dir, 90.0, f"{detail} (1 of 2)")
                and self._execute_turn(turn_dir, 90.0, f"{detail} (2 of 2)"))

    def _survey_worker(self, captures: int, distance_m: float, side: str):
        """
        One automatic survey run:

          2. drive forward `distance_m`
          3. turn 90 degrees toward the crop
          4. capture, evaluate, save to the database
          5. turn 90 degrees back onto the row
          6. repeat 2-5 until `captures` samples are taken
          7. turn 180 degrees and drive back to the start
        """
        back = "right" if side == "left" else "left"
        est_total = max(1.0, float(self.survey_state.get("est_total_s", 0.0)))
        t_start = time.monotonic()

        def tick(done: bool = False):
            elapsed = time.monotonic() - t_start
            self._survey_set(
                elapsed_s=round(elapsed, 1),
                progress=1.0 if done else round(min(0.99, elapsed / est_total), 3),
            )

        try:
            for i in range(1, captures + 1):
                label = f"Capture {i} of {captures}"
                if not self.survey_active:
                    break

                # Step 2 — forward to the next sampling point
                self._survey_set(capture_index=i, phase="driving",
                                 phase_detail=f"{label}: driving {distance_m:g} m")
                tick()
                if not self._survey_drive(distance_m, f"{label}: driving {distance_m:g} m"):
                    break
                tick()

                # Step 3 — face the crop
                self._survey_set(phase="turning_to_crop",
                                 phase_detail=f"{label}: turning {side} to face the crop")
                if not self._execute_turn(side, 90.0, f"{label}: turning {side}"):
                    break
                tick()

                # Step 4 — capture, evaluate, store
                self._survey_set(phase="capturing",
                                 phase_detail=f"{label}: steadying, then evaluating the canopy")
                time.sleep(1.0)
                if not self.survey_active:
                    break

                rec_id = self._auto_sample_frame_if_available()
                ids = [r for r in self.survey_state.get("record_ids", [])]
                if rec_id:
                    ids.append(rec_id)
                self._survey_set(
                    record_ids=ids,
                    last_capture_id=rec_id,
                    captures_done=i,
                    phase_detail=(f"{label}: saved record {rec_id}" if rec_id
                                  else f"{label}: no usable frame, nothing saved"),
                )
                time.sleep(0.5)
                tick()
                if not self.survey_active:
                    break

                # Step 5 — square back up onto the row
                self._survey_set(phase="turning_back",
                                 phase_detail=f"{label}: turning {back} back onto the row")
                if not self._execute_turn(back, 90.0, f"{label}: turning {back} back"):
                    break
                tick()

            # Step 7 — turn around and retrace the whole row
            if self.survey_active:
                self._survey_set(phase="turning_around",
                                 phase_detail="Last capture done · turning 180° to head back")
                if self._survey_turn_180(side, "Turning around"):
                    total_back = captures * distance_m
                    self._survey_set(phase="returning", distance_done_m=0.0,
                                     phase_detail=f"Returning to start · {total_back:g} m")
                    tick()
                    self._survey_drive(total_back, f"Returning to start · {total_back:g} m")

            if self.survey_active:
                saved = len([r for r in self.survey_state.get("record_ids", []) if r])
                self._survey_set(
                    phase="completed",
                    phase_detail=(f"Survey complete · {saved} of {captures} captures saved · "
                                  "rover is back at the start"),
                )
                tick(done=True)
        except Exception as exc:                        # never leave the motors running
            self._survey_set(phase="aborted", phase_detail=f"Survey failed: {exc}")
        finally:
            self._survey_halt()
            self.survey_active = False
            self._survey_yield_to_manual = False
            self.survey_state["active"] = False
            self.survey_state["elapsed_s"] = round(time.monotonic() - t_start, 1)

    # ---------------------------------------------------------------- modules
    def module_status(self) -> list[dict]:
        """
        Presence of every hardware module the rover needs, for the top status
        strip. `present` is True only when the module is actually answering —
        simulation and stale telemetry both count as missing so the operator is
        never told a module is there when it is not.

        Order matters: it is the order the modules are listed in the
        "... not found." message.
        """
        now = time.monotonic()
        link = self.motors.link_status()
        telemetry_ok = bool(link.get("telemetry_ok"))
        simulating = bool(link.get("simulating"))

        # ESP32: the board must have actually spoken over USB serial (an open
        # port alone is not proof), or the Wi-Fi AP telemetry must be fresh.
        esp32_wifi_fresh = (now - max(self._esp_wifi_imu_ts, self._esp_wifi_gps_ts)) < 3.0
        esp32_present = (telemetry_ok and bool(link.get("data_seen"))) or esp32_wifi_fresh

        # Motor drivers: at least one BTS7960 reporting itself connected over a
        # live link. Simulated duty mirroring is not hardware.
        left = link.get("left") or {}
        right = link.get("right") or {}
        motors_present = (
            not simulating
            and telemetry_ok
            and (bool(left.get("reported")) or bool(right.get("reported")))
        )

        return [
            {"key": "raspberry_pi", "label": "Raspberry Pi", "present": host_is_raspberry_pi() or bool(getattr(self.camera, "_is_picam2", False))},
            {"key": "esp32", "label": "ESP32", "present": esp32_present},
            {"key": "imu", "label": "IMU", "present": bool(self.imu_ok)},
            {"key": "gps", "label": "GPS", "present": self.gps_state in ("fix", "searching")},
            {"key": "motors", "label": "Motors", "present": motors_present},
        ]

    def _check_esp32_silence(self, now: float):
        """Drop readings that stopped arriving, instead of showing the last ones.

        Without this a lost ESP32 link froze the tilt at its last value, so the
        tilt limit could no longer stop a survey or lock Capture.
        """
        heard = max(self._esp_wifi_imu_ts, self._serial_imu_ts)
        if self.imu_ok and heard and now - heard > ESP32_SILENT_S:
            self.imu._ok = False        # so the next USB reading reports it back
            self.imu_ok = False
            self.roll = self.pitch = 0.0
        heard = max(self._esp_wifi_gps_ts, self._serial_gps_ts)
        if self.gps_state != "none" and heard and now - heard > 5.0:
            self.gps_state = "none"
            self.sats = 0
        heard = max(self._esp_wifi_imu_ts, self._esp_wifi_gps_ts, self._serial_imu_ts)
        if (self.survey_active and heard and now - heard > ESP32_SILENT_S
                and not self.serial_link_live()):
            self.stop_auto_survey("lost contact with the ESP32")

    def _loop(self):
        last_tick = time.monotonic()
        last_imu_retry = 0.0
        last_gps_scan = 0.0
        last_esp_wifi_poll = 0.0
        while self._running:
            now = time.monotonic()

            # 0a. Stop a held manual command when the operator's page goes
            #     quiet. A survey is left running: it is a planned sequence
            #     that stops on its own, on Abort, or on the tilt cut-off.
            if (self.motor_cmd in ("forward", "backward", "left", "right")
                    and not self.survey_active
                    and self.last_client_poll
                    and (now - self.last_client_poll) > CLIENT_TIMEOUT_S):
                self.execute_drive("stop")

            #     A held command is sent once and never repeated: the ESP32 keeps
            #     driving until it is told to stop, and every repeat would reset
            #     its straight-line heading and let the rover drift.

            # 1. Read the MPU-6050. The ESP32 owns the sensor (I2C on its
            #    GPIO 21/22) and forwards roll/pitch/yaw at 20 Hz; the Pi only
            #    receives them.
            if self.imu._ok or (now - last_imu_retry) >= 2.0:
                if not self.imu._ok:
                    last_imu_retry = now
                try:
                    self.imu._poll()
                except Exception:
                    pass

            # 1b. Sync MPU-6050 & NEO-6M GPS telemetry from ESP32 AP over Wi-Fi whenever serial isn't supplying live IMU
            # "Live" means a reading really arrived over USB in the last second. An open
            # port is not enough: the Pi's own UART opens with nothing connected to it.
            serial_imu_live = self.imu._bridge.connected and (now - self._serial_imu_ts) < 1.0
            serial_gps_live = (now - self._serial_gps_ts) < 3.0
            if (not serial_imu_live or not serial_gps_live) and (now - last_esp_wifi_poll) >= 0.20:
                last_esp_wifi_poll = now
                try:
                    import urllib.request, json
                    req = urllib.request.Request("http://192.168.4.1/telemetry")
                    with urllib.request.urlopen(req, timeout=0.6) as resp:
                        if resp.status == 200:
                            tdata = json.loads(resp.read().decode())
                            if tdata.get("mpu_ok") and not serial_imu_live:
                                self._esp_wifi_imu_ts = now
                                self.imu._bridge._current_yaw = float(tdata.get("yaw", 0.0))
                                self.imu._bridge._current_pitch = float(tdata.get("pitch", 0.0))
                                self.imu._bridge._current_roll = float(tdata.get("roll", 0.0))
                                self.imu._ok = True
                                self.imu_ok = True
                                self.yaw = round(self.imu._bridge._current_yaw, 1)
                                self.pitch = round(self.imu._bridge._current_pitch, 1)
                                self.roll = round(self.imu._bridge._current_roll, 1)
                                self._check_tilt_cutoff()
                            # Sync NEO-6M GPS if present on ESP32
                            if "gps_state" in tdata:
                                self._esp_wifi_gps_ts = now
                                gstate = str(tdata.get("gps_state", "none"))
                                self.gps_state = gstate
                                self.sats = int(tdata.get("sats", 0) or 0)
                                if gstate == "fix":
                                    self.lat = float(tdata.get("lat", self.lat))
                                    self.lon = float(tdata.get("lon", self.lon))
                                    self._note_gps_fix(self.lat, self.lon)
                except Exception:
                    pass

            self._check_esp32_silence(time.monotonic())

            # 2. Read the NEO-6M. The ESP32 owns it too (UART2 on its
            #    GPIO 16/17 at 9600 baud) and forwards the parsed position.
            if self.gps._serial is None and (now - last_gps_scan) >= 2.0:
                last_gps_scan = now
                try:
                    self.gps._try_open()
                except Exception:
                    pass
            try:
                self.gps._poll()
            except Exception:
                pass

            # 1-second tick: refresh the GPS fix state.
            if (now - last_tick) >= 1.0:
                last_tick = now
                try:
                    self.gps._emit_status()
                except Exception:
                    pass
            time.sleep(0.05)


hub = WebHardwareHub()


@asynccontextmanager
async def lifespan(_app: FastAPI):
    hub.start()
    yield
    hub.stop()


app = FastAPI(title="RiceTrack Web Application", version="1.0.0", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


rover_sync.setup(app, hub, host_is_raspberry_pi)      # the Sync button (Records tab)


class DriveRequest(BaseModel):
    command: str
    client: str = ""      # which open page sent it
    seq: int = 0          # that page's command number


class CameraSelectRequest(BaseModel):
    index: int


class ValidationInput(BaseModel):
    record_id: str
    manual_height: float
    manual_panel: int        # Leaf Color Chart panel the validator picked (2-5)
    notes: str = ""


class VarietyInput(BaseModel):
    name: str
    # Leaf Color Chart bands: {"2": [lo, hi], "3": [...], "4": [...], "5": [...]}.
    panels: dict[str, list[float]] | None = None
    # Older clients send only the healthy band (Panel 4).
    hue_lo: int | None = None
    hue_hi: int | None = None
    height_lo: float | None = None
    height_hi: float | None = None
    p5_healthy: bool | None = None      # Panel 5 (dark green) also counts as healthy
    color_weight: int | None = None     # leaf colour's share of the Health Index, %


class RoverSettingsInput(BaseModel):
    pole: float | None = None             # camera height above ground, m
    camera_distance: float | None = None  # camera to crop row, m
    camera_tilt: float | None = None      # camera's fixed downward tilt, degrees
    crop_offset: float | None = None      # plant base below the rover's ground, m
    gps_n: int | None = None
    tilt: int | None = None
    sec_per_meter: float | None = None


class AutoSurveyRequest(BaseModel):
    captures: int = 3
    distance_m: float = 3.0
    side: str = "left"   # which side of the rover the crop rows are on


# A height reading needs the rover this close to level: tilting the camera by
# 1 degree moves the reading by about 1.7 cm per metre of distance to the crop.
HEIGHT_MAX_TILT_DEG = 3.0


def _rover_tilt() -> float | None:
    return max(abs(hub.roll), abs(hub.pitch)) if hub.imu_ok else None


def _capture_info() -> dict:
    """Time, averaged GPS and tilt at the moment a photo is taken (FR4)."""
    return {"captured_at": database.local_now().isoformat(timespec="seconds"),
            "gps": hub.capture_gps(), "tilt": _rover_tilt()}


def _measure_height(mask: np.ndarray, live: bool, tilt: float | None = None) -> HeightResult:
    """Plant height from the leaf mask, using the camera setup on the Standards tab.

    `live` is True for photos the rover camera took; `tilt` is the rover's tilt
    at that moment, or None when the IMU was not answering. Uploaded photos are assumed to come from the same
    camera setup.
    """
    # The rover camera knows its own field of view; uploads assume the default module.
    vfov = (hub.camera.vfov_deg if live else None) or CAMERA_VFOV_DEG
    est = estimate_canopy_height(mask, float(STANDARDS["pole"]),
                                 float(STANDARDS["camera_distance"]), vfov_deg=vfov,
                                 tilt_deg=float(STANDARDS.get("camera_tilt", 0.0)),
                                 base_offset_m=float(STANDARDS.get("crop_offset", 0.0)))
    if live and tilt is not None:
        if tilt > HEIGHT_MAX_TILT_DEG and est.measured:
            return dc_replace(
                est, avg_cm=None, min_cm=None, max_cm=None,
                reason=f"Rover tilted {tilt:.1f}°; height needs it within {HEIGHT_MAX_TILT_DEG:g}° of level.",
            )
    return est


def _measurement_fields(result, height: HeightResult) -> dict:
    """Record fields beyond the leaf colour: DGCI and, when measured, height."""
    fields = {"dgci": result.dgci}
    if height.measured:
        fields.update(avg_height=height.avg_cm, min_height=height.min_cm, max_height=height.max_cm)
    return fields


def _height_payload(height: HeightResult) -> dict:
    return {
        "measured": height.measured,
        "avg_cm": height.avg_cm, "min_cm": height.min_cm, "max_cm": height.max_cm,
        "window_cm": list(height.window_cm),
        "reason": height.reason,
    }


def _height_summary(height: HeightResult) -> str:
    if height.measured:
        return f"Height {height.avg_cm:.0f} cm ({height.min_cm:.0f}-{height.max_cm:.0f})"
    return f"Height not measured: {height.reason}"


def _evaluate_and_persist_frame(img_bgr: np.ndarray, live: bool = False,
                                info: dict | None = None) -> dict:
    # `info` was noted when the photo was taken, which can be a while before
    # Evaluate is pressed. The rover may have moved since.
    info = info or _capture_info()
    orig_url = _frame_to_data_url(img_bgr)
    try:
        result = evaluate(img_bgr)
    except NoVegetationDetected as exc:
        return {"error": str(exc), "original_image": orig_url}
    except Exception as exc:
        return {"error": f"Evaluation failed: {exc}", "original_image": orig_url}

    seg_bgr = overlay_mask(img_bgr, result.mask)
    seg_url = _frame_to_data_url(seg_bgr)
    summary = (
        f"{result.panel} · Hue {result.median_hue:.0f} · "
        f"Coverage {result.coverage_pct:.0f}% · "
        f"Lab {result.lab_l:.0f}/{result.lab_a:.0f}/{result.lab_b:.0f}"
    )

    # Only a real fix is stored, averaged over the last gps_n readings (FR4).
    # Without a fix the record keeps an empty GPS field instead of a guess.
    gps_str, gps_samples = info["gps"]
    rec_dict = {
        "avg_hue": result.median_hue,
        "leaf_report": result.tone,
        "image": encode_thumbnail(img_bgr),
        "raw_bgr": img_bgr,
        "seg_bgr": seg_bgr,
        "lab_l": result.lab_l,
        "lab_a": result.lab_a,
        "lab_b": result.lab_b,
        "hue_method": "median",
        "segmentation_v_min": 12,
        "gps": gps_str,
        "captured_at": info["captured_at"],
    }
    height = _measure_height(result.mask, live, info["tilt"])
    rec_dict.update(_measurement_fields(result, height))
    record_id = database.insert_record(rec_dict)
    saved_file = rec_dict.get("saved_file_path") or ""
    # The verdict above came from the current standard; say which one.
    variety = rec_dict.get("variety_name") or STANDARDS["variety"]
    lo, hi = healthy_hue_span(lcc_bands())
    summary = (f"{summary} · {_height_summary(height)} · "
               f"Health Index {rec_dict['health_index']:.0f}% · vs {variety}")

    return {
        "record_id": record_id,
        "variety": variety,
        "healthy_hue": [lo, hi],
        "status": rec_dict["status_final"],
        "health_index": rec_dict["health_index"],
        "panel": result.panel,
        "tone": result.tone,
        "median_hue": result.median_hue,
        "dgci": round(result.dgci, 3),
        "height": _height_payload(height),
        "coverage_pct": result.coverage_pct,
        "lab_l": result.lab_l,
        "lab_a": result.lab_a,
        "lab_b": result.lab_b,
        "summary": summary,
        "original_image": orig_url,
        "segmented_image": seg_url,
        "saved_file": saved_file,
        "gps": gps_str,
        "gps_samples": gps_samples,
    }


@app.get("/", response_class=HTMLResponse)
def index():
    # The page holds its own styles, scripts and map library. no-store makes the
    # browser load the new page after an update instead of an old cached copy.
    return HTMLResponse(TEMPLATE_PATH.read_text(encoding="utf-8"),
                        headers={"Cache-Control": "no-store"})


@app.get("/api/telemetry")
def get_telemetry(client_time: str | None = None, client: str = ""):
    if client_time:
        database.set_client_time(client_time)
    # Only the page that is driving keeps a held command alive. A second phone or
    # laptop with the page open must not.
    if not hub.drive_client or client == hub.drive_client:
        hub.last_client_poll = time.monotonic()
    return {
        "roll": hub.roll,
        "pitch": hub.pitch,
        "yaw": hub.yaw,
        "imu_ok": hub.imu_ok,
        "speed": hub.speed,
        "motor_cmd": hub.motor_cmd,
        "gps_state": hub.gps_state,
        "lat": hub.lat,
        "lon": hub.lon,
        "sats": hub.sats,
        "gps_samples": len(hub._gps_fixes),
        "camera_connected": hub.camera.is_connected,
        "camera_index": hub.camera.camera_index,
        # What the camera layer actually opened, not what was asked for.
        "camera_label": hub.camera.label,
        "camera_detail": hub.camera.detail,
        "motor_link": hub.motors.link_status(),
        "modules": hub.module_status(),
        "survey": hub.get_survey_status(),
        "survey_cal": {
            "sec_per_meter": float(STANDARDS.get("sec_per_meter", 3.0)),
            "sec_per_90deg": SURVEY_SEC_PER_90DEG,
            "capture_dwell_s": SURVEY_CAPTURE_DWELL_S,
            "max_captures": SURVEY_MAX_CAPTURES,
            "max_distance_m": SURVEY_MAX_DISTANCE_M,
        },
    }


# Live view quality. This is a preview only: Capture, Evaluate and the automatic
# survey read the camera frame itself (1640x1232 on the Pi camera), so these two
# numbers never change a saved photo or a measurement. Raise them for a sharper
# live view, lower them for a faster one.
LIVE_VIEW_WIDTH = 480
LIVE_VIEW_JPEG_QUALITY = 60


@app.get("/api/live_frame")
def live_frame(overlay: int = Query(0)):
    """One small JPEG of the newest camera frame.

    The page asks for the next picture only after the last one has arrived. A
    continuous stream kept sending on a slow link, so old frames queued up and
    the view fell seconds behind the rover.
    """
    frame = hub.camera.last_frame if hub.camera.is_connected else None
    if frame is None:
        return Response(status_code=503)
    h, w = frame.shape[:2]
    if w > LIVE_VIEW_WIDTH:
        frame = cv2.resize(frame, (LIVE_VIEW_WIDTH, int(h * LIVE_VIEW_WIDTH / w)),
                           interpolation=cv2.INTER_AREA)
    if overlay:
        try:
            frame = overlay_mask(frame, evaluate(frame).mask)
        except NoVegetationDetected:
            pass
    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, LIVE_VIEW_JPEG_QUALITY])
    if not ok:
        return Response(status_code=503)
    return Response(content=buf.tobytes(), media_type="image/jpeg",
                    headers={"Cache-Control": "no-store"})


@app.post("/api/drive")
def drive_rover(req: DriveRequest):
    hub.execute_drive(req.command, req.client, req.seq)
    return {"ok": True, "command": hub.motor_cmd, "speed": hub.speed}


class TurnRequest(BaseModel):
    direction: str
    degrees: float = 90.0


@app.post("/api/turn")
def turn_rover(req: TurnRequest):
    return hub.manual_turn(req.direction, req.degrees)


@app.post("/api/auto_survey/start")
def start_auto_survey(req: AutoSurveyRequest):
    return hub.start_auto_survey(req.captures, req.distance_m, req.side)


@app.post("/api/auto_survey/stop")
def stop_auto_survey():
    return hub.stop_auto_survey("aborted from the Control tab")


@app.get("/api/auto_survey/status")
def get_auto_survey_status():
    return hub.get_survey_status()


@app.get("/api/auto_survey/estimate")
def get_auto_survey_estimate(
    captures: int = Query(3, ge=0, le=SURVEY_MAX_CAPTURES),
    distance_m: float = Query(3.0, ge=0.0, le=SURVEY_MAX_DISTANCE_M),
):
    return WebHardwareHub.survey_estimate(captures, distance_m)


@app.post("/api/camera/select")
def select_camera(req: CameraSelectRequest):
    hub.camera.set_camera_index(req.index)
    return {"ok": True, "camera_index": req.index}


@app.post("/api/evaluate_upload")
async def evaluate_upload(file: UploadFile = File(...)):
    raw = await file.read()
    arr = np.frombuffer(raw, dtype=np.uint8)
    img = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if img is None:
        return {"error": "Could not decode uploaded image file."}
    return _evaluate_and_persist_frame(img)


# Two-step capture (same flow as the November desktop app):
#   1. /api/capture_still takes a full-resolution photo and returns it for review.
#   2. /api/evaluate_pending segments, classifies and saves that photo.
_pending_lock = threading.Lock()
_pending_still: tuple[np.ndarray, dict] | None = None    # (photo, _capture_info())


@app.post("/api/capture_still")
def capture_still():
    global _pending_still
    frame = hub.camera.capture_still()
    if frame is None:
        return {"ok": False, "error": "No camera frame available. Check the camera or upload a photo."}
    info = _capture_info()
    with _pending_lock:
        _pending_still = (frame, info)
    return {"ok": True, "image": _frame_to_data_url(frame)}


@app.post("/api/evaluate_pending")
def evaluate_pending():
    global _pending_still
    with _pending_lock:
        pending = _pending_still
    if pending is None:
        return {"error": "No captured photo to evaluate. Press Capture first."}
    res = _evaluate_and_persist_frame(pending[0], live=True, info=pending[1])
    if "error" not in res:
        with _pending_lock:
            _pending_still = None
    return res


@app.post("/api/capture_live")
@app.post("/api/capture_evaluate")
def capture_live():
    frame = hub.camera.capture_still()
    if frame is None:
        return {"ok": False, "error": "No live camera frame available. Upload or select a sample photo."}
    res = _evaluate_and_persist_frame(frame, live=True)
    if isinstance(res, dict):
        res["ok"] = "error" not in res
    return res


# ---------------------------------------------------------------------------
# Field map
# ---------------------------------------------------------------------------
# Field map. Each site keeps its own plots and its own rover path, so a new
# test site is a new field instead of extra plots on the old site's map.


class PlotInput(BaseModel):
    name: str
    corners: list[list[float]]          # [[lat, lon], ...], at least 3
    variety_id: int | None = None
    site_id: int | None = None         # None = the default site


class SiteInput(BaseModel):
    name: str
    path: list[list[float]] = []        # rover driving line [[lat, lon], [lat, lon]]


@app.get("/api/map")
def get_map(date: str | None = None, site: int | None = None):
    """One field's plots with their status on one inspection day.

    Defaults to the newest day and the site the database lists first."""
    sites = database.list_sites()
    if sites and site not in [s["id"] for s in sites]:
        site = sites[0]["id"]      # no site picked yet, or it was deleted
    data = database.map_overview(date, site)
    data["varieties"] = [{"id": v["id"], "name": v["name"]} for v in database.list_varieties()]
    return data


@app.post("/api/sites")
def create_site(req: SiteInput):
    try:
        return {"ok": True, "site": database.save_site(None, req.name, req.path)}
    except ValueError as exc:
        return _bad_request(exc)


@app.put("/api/sites/{site_id}")
def update_site(site_id: int, req: SiteInput):
    try:
        return {"ok": True, "site": database.save_site(site_id, req.name, req.path)}
    except ValueError as exc:
        return _bad_request(exc)


@app.delete("/api/sites/{site_id}")
def remove_site(site_id: int):
    try:
        database.delete_site(site_id)
        return {"ok": True}
    except ValueError as exc:
        return _bad_request(exc)


@app.post("/api/plots")
def create_plot(req: PlotInput):
    try:
        return {"ok": True,
                "plot": database.save_plot(None, req.name, req.corners,
                                           req.variety_id, req.site_id)}
    except ValueError as exc:
        return _bad_request(exc)


@app.put("/api/plots/{plot_id}")
def update_plot(plot_id: int, req: PlotInput):
    try:
        return {"ok": True,
                "plot": database.save_plot(plot_id, req.name, req.corners,
                                           req.variety_id, req.site_id)}
    except ValueError as exc:
        return _bad_request(exc)


@app.delete("/api/plots/{plot_id}")
def remove_plot(plot_id: int):
    database.delete_plot(plot_id)
    return {"ok": True}


@app.get("/api/records")
def get_records(
    month: str = "All",
    plot: str = "All",
    variant: str = "All",
    status: str = "All",
):
    rows = database.fetch_records(month=month, plot=plot, variant=variant, status=status)
    formatted = []
    for r in rows:
        formatted.append(
            {
                "id": r["id"],
                "captured_at": r["captured_at"],
                "captured_short": _format_date_short(r["captured_at"]),
                "captured_full": _format_date_full(r["captured_at"]),
                "plot": r["plot"],
                "variant": r["variant"],
                "gps": r["gps"],
                "avg_height": float(r["avg_height"]),
                "height_measured": r["height_report"] != database.HEIGHT_NOT_MEASURED,
                "avg_hue": float(r["avg_hue"]),
                "height_report": r["height_report"],
                "leaf_report": r["leaf_report"],
                "status": r["status"],
                "lab_l": r.get("lab_l"),
                "lab_a": r.get("lab_a"),
                "lab_b": r.get("lab_b"),
                "min_height": r.get("min_height"),
                "max_height": r.get("max_height"),
                "dgci": r.get("dgci"),
                "health_index": r.get("health_index"),
                "plot_id": r.get("plot_id"),
                "variety_id": r.get("variety_id"),
                # Where the image files are on the computer running RiceTrack
                "file_path": r.get("file_path") if database.record_file(r.get("file_path")) else None,
                "photo_device": r.get("photo_device"),    # who has the full photo, if not us
                "seg_path": r.get("seg_path") if database.record_file(r.get("seg_path")) else None,
            }
        )
    return {
        "records": formatted,
        "filters": {
            "months": database.distinct_months(),
            "plots": database.distinct("plot"),
            "variants": database.distinct("variant"),
            "statuses": database.distinct("status"),
        },
        # Choices for the edit form
        "plot_choices": [{"id": p["id"], "name": p["name"], "variety_id": p["variety_id"]}
                         for p in database.list_plots()],
        "variety_choices": [{"id": v["id"], "name": v["name"]} for v in database.list_varieties()],
        "captures_folder": str(database.CAPTURES_DIR),
    }


class RecordEdit(BaseModel):
    plot: str = "auto"            # "auto", "none" or a plot id
    variety_id: int
    gps: str = ""
    height_cm: float | None = None    # None = not measured
    keep_height: bool = False         # older pages don't send a height


@app.put("/api/records/{record_id}")
def edit_record(record_id: str, req: RecordEdit):
    try:
        height = "keep" if req.keep_height else req.height_cm
        return {"ok": True, "record": _json_safe(database.update_record(
            record_id, req.plot, req.variety_id, req.gps, height))}
    except ValueError as exc:
        return _bad_request(exc)


@app.delete("/api/records/{record_id}")
def remove_record(record_id: str):
    database.delete_record(record_id)
    return {"ok": True}


def _json_safe(rec: dict) -> dict:
    return {k: v for k, v in rec.items() if not isinstance(v, (bytes, memoryview))}


@app.get("/api/records/{record_id}/image")
def get_record_image(record_id: str, kind: str = "thumb", download: bool = False):
    """kind: "thumb" (small, from the database), "full" or "segmented" (files)."""
    with database._connect() as conn:
        row = conn.execute("SELECT image, file_path, seg_path FROM records WHERE id = ?",
                           (record_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="Record not found")
    if kind in ("full", "segmented"):
        path = database.record_file(row["file_path"] if kind == "full" else row["seg_path"])
        if path is None:
            raise HTTPException(status_code=404, detail="Image file not found")
        return FileResponse(path, media_type="image/jpeg",
                            filename=path.name if download else None)
    if not row["image"]:
        raise HTTPException(status_code=404, detail="Image not found")
    return Response(content=bytes(row["image"]), media_type="image/jpeg")


@app.get("/api/records/export.csv")
def export_records_csv():
    rows = database.fetch_records()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "id",
            "captured_at",
            "plot",
            "variant",
            "gps",
            "avg_height_cm",
            "min_height_cm",
            "max_height_cm",
            "median_hue",
            "dgci",
            "lab_l",
            "lab_a",
            "lab_b",
            "leaf_report",
            "height_report",
            "health_index",
            "status",
        ]
    )
    for r in rows:
        writer.writerow(
            [
                r["id"],
                r["captured_at"],
                r["plot"],
                r["variant"],
                r["gps"],
                # Blank rather than the 100 cm placeholder when nothing measured it.
                "" if r["height_report"] == database.HEIGHT_NOT_MEASURED else r["avg_height"],
                "" if r.get("min_height") is None else r["min_height"],
                "" if r.get("max_height") is None else r["max_height"],
                r["avg_hue"],
                "" if r.get("dgci") is None else round(r["dgci"], 4),
                r.get("lab_l"),
                r.get("lab_a"),
                r.get("lab_b"),
                r["leaf_report"],
                r["height_report"],
                "" if r.get("health_index") is None else r["health_index"],
                r["status"],
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="ricetrack_records.csv"'},
    )


@app.get("/api/validation")
def get_validation():
    return {
        "metrics": database.validation_metrics(),
        "rows": database.fetch_validation_pairs(),
        # Panel choices for the reference-reading form, named as on the chart
        "panels": [{"n": n, "name": panel, "tone": tone} for n, panel, tone in LCC_PANELS],
    }


@app.post("/api/validation")
def add_validation(req: ValidationInput):
    try:
        val_id = database.insert_validation_reading(
            record_id=req.record_id,
            manual_height=req.manual_height,
            manual_panel=req.manual_panel,
            notes=req.notes,
        )
        return {"ok": True, "validation_id": val_id}
    except Exception as exc:
        return JSONResponse(status_code=400, content={"error": str(exc)})


class ValidationEdit(BaseModel):
    manual_height: float
    manual_panel: int
    notes: str = ""


@app.put("/api/validation/{validation_id}")
def edit_validation(validation_id: int, req: ValidationEdit):
    try:
        database.update_validation_reading(validation_id, req.manual_height,
                                           req.manual_panel, req.notes)
        return {"ok": True}
    except ValueError as exc:
        return _bad_request(exc)


@app.delete("/api/validation/{validation_id}")
def remove_validation(validation_id: int):
    database.delete_validation_reading(validation_id)
    return {"ok": True}


@app.get("/api/validation/export.csv")
def export_validation_csv():
    rows = database.fetch_validation_pairs()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(
        [
            "validation_id",
            "capture",
            "captured_at",
            "plot",
            "cv_height_cm",
            "reference_height_cm",
            "height_error_cm",
            "cv_median_hue",
            "cv_panel",
            "reference_panel",
            "panel_error",
            "cv_lab_l",
            "cv_lab_a",
            "cv_lab_b",
            "color_score",
            "height_score",
            "health_index",
            "status",
            "notes",
        ]
    )
    for row in rows:
        # Blank rather than the 100 cm placeholder when nothing measured it.
        measured = row["cv_height_report"] != database.HEIGHT_NOT_MEASURED
        writer.writerow(
            [
                row["validation_id"],
                row["record_id"],
                row["captured_at"],
                row["plot"],
                row["cv_height"] if measured else "",
                row["manual_height"],
                round(row["height_error"], 2) if measured else "",
                row["cv_hue"],
                "" if row["cv_panel"] is None else row["cv_panel"],
                row["manual_panel"],
                "" if row["panel_error"] is None else row["panel_error"],
                row["cv_lab_l"],
                row["cv_lab_a"],
                row["cv_lab_b"],
                round(row["color_score"], 2),
                round(row["height_score"], 2),
                round(row["health_index"], 2),
                row["status"],
                row["notes"],
            ]
        )
    return Response(
        content=buf.getvalue(),
        media_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="validation.csv"'},
    )


def _bad_request(exc: Exception) -> JSONResponse:
    return JSONResponse(status_code=400, content={"ok": False, "error": str(exc)})


def _standards_payload() -> dict:
    current = database.get_current_variety()
    return {
        "variety": STANDARDS["variety"],
        "variety_id": current["id"] if current else None,
        "hue": list(STANDARDS["hue"]),
        "panels": {str(n): list(b) for n, b in lcc_bands().items()},
        "p5_healthy": bool(STANDARDS.get("p5_healthy", True)),
        "color_weight": int(STANDARDS.get("color_weight", database.DEFAULT_COLOR_WEIGHT)),
        "height": list(STANDARDS["height"]),
        **database.get_rover_settings(),
    }


@app.get("/api/standards")
def get_standards():
    """The current standard (what evaluation uses) plus rover-wide settings."""
    return _standards_payload()


def _panels_from(req_panels, hue_lo, hue_hi, base: dict | None) -> dict | None:
    """Panels to save: the full set if sent, else `base` with only Panel 4
    replaced (older clients), else None to keep what is stored."""
    if req_panels:
        return {int(k): v for k, v in req_panels.items()}
    if hue_lo is not None and hue_hi is not None:
        if base:
            out = {int(k): v for k, v in base.items()}
            out[4] = [hue_lo, hue_hi]
            return out
        return default_lcc_panels(hue_lo, hue_hi)
    return None


# ---------------------------------------------------------------- varieties
@app.get("/api/varieties")
def list_varieties():
    current = database.get_current_variety()
    return {
        "varieties": database.list_varieties(),
        "current_id": current["id"] if current else None,
        "limits": {
            "hue": [database.HUE_MIN, database.HUE_MAX],
            "height": [database.HEIGHT_MIN, database.HEIGHT_MAX],
            "name_max": database.VARIETY_NAME_MAX,
        },
    }


@app.post("/api/varieties")
def create_variety(req: VarietyInput):
    """Add a variety. Anything left out is copied from the current standard."""
    try:
        panels = _panels_from(req.panels, req.hue_lo, req.hue_hi, None) or lcc_bands()
        v = database.create_variety(
            req.name,
            panels,
            req.height_lo if req.height_lo is not None else STANDARDS["height"][0],
            req.height_hi if req.height_hi is not None else STANDARDS["height"][1],
            req.p5_healthy if req.p5_healthy is not None else STANDARDS.get("p5_healthy", True),
            req.color_weight if req.color_weight is not None
            else STANDARDS.get("color_weight", database.DEFAULT_COLOR_WEIGHT),
        )
    except ValueError as exc:
        return _bad_request(exc)
    return {"ok": True, "variety": v}


@app.put("/api/varieties/{variety_id}")
def update_variety(variety_id: int, req: VarietyInput):
    """Rename and/or save a variety's ranges. Re-judges that variety's records."""
    existing = database.get_variety(variety_id)
    if existing is None:
        return JSONResponse(status_code=404, content={"ok": False, "error": "That variety no longer exists."})
    try:
        v = database.update_variety(
            variety_id,
            req.name,
            _panels_from(req.panels, req.hue_lo, req.hue_hi, existing["panels"]),
            req.height_lo,
            req.height_hi,
            req.p5_healthy,
            req.color_weight,
        )
    except ValueError as exc:
        return _bad_request(exc)
    return {"ok": True, "variety": v, "standards": _standards_payload()}


@app.post("/api/lcc_calibration")
async def lcc_calibration(file: UploadFile | None = File(None)):
    """Suggest LCC hue bands from a photo of the physical Leaf Color Chart.

    Uses the uploaded photo, or a still from the rover camera when none is
    sent. Nothing is saved: the Standards tab fills the bands in for review.
    """
    if file is not None:
        img = cv2.imdecode(np.frombuffer(await file.read(), dtype=np.uint8), cv2.IMREAD_COLOR)
        if img is None:
            return _bad_request(ValueError("Could not read that image file."))
    else:
        img = hub.camera.capture_still()
        if img is None:
            return _bad_request(ValueError("No camera frame. Connect the camera or choose a photo."))
    try:
        result = calibrate_lcc(img, lcc_bands())
    except LccCalibrationError as exc:
        return _bad_request(exc)
    return {"ok": True, **result,
            "colour_locked": bool(file is None and hub.camera.colour_locked)}


@app.post("/api/varieties/{variety_id}/current")
def set_current_variety(variety_id: int):
    """Make this variety the standard every new evaluation is judged against."""
    try:
        v = database.set_current_variety(variety_id)
    except ValueError as exc:
        return _bad_request(exc)
    return {"ok": True, "variety": v, "standards": _standards_payload()}


@app.delete("/api/varieties/{variety_id}")
def delete_variety(variety_id: int):
    try:
        database.delete_variety(variety_id)
    except ValueError as exc:
        return _bad_request(exc)
    return {"ok": True}


# ------------------------------------------------------------ rover settings
@app.get("/api/rover_settings")
def get_rover_settings():
    # camera_vfov is read-only: the fitted camera's vertical field of view, for
    # the Standards tab's "Measurable height" readout.
    return {**database.get_rover_settings(),
            "camera_vfov": hub.camera.vfov_deg or CAMERA_VFOV_DEG}


@app.post("/api/rover_settings")
def save_rover_settings(req: RoverSettingsInput):
    """Camera height, camera-to-crop distance and rover limits. Shared by all varieties."""
    try:
        out = database.save_rover_settings(req.model_dump())
    except ValueError as exc:
        return _bad_request(exc)
    return {"ok": True, "settings": out}


@app.get("/api/manuals/download.pdf")
def download_pdf_manual():
    pdf_path = pdf_manuals.generate_pdf_file()
    return Response(
        content=pdf_path.read_bytes(),
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'attachment; filename="{pdf_path.name}"'
        },
    )



if __name__ == "__main__":
    import socket
    import webbrowser

    host = os.environ.get("RICETRACK_HOST", "0.0.0.0")
    port = int(os.environ.get("RICETRACK_PORT", "8000"))

    # Find the first available port starting at 8000 so Errno 10048 never occurs
    for candidate_port in range(port, port + 20):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            try:
                sock.bind((host, candidate_port))
                port = candidate_port
                break
            except OSError:
                continue

    url = f"http://localhost:{port}"
    print(f"RiceTrack Web App running at {url} (LAN: http://{host}:{port})")
    
    def _safe_open_browser():
        try:
            if os.name == "nt" or bool(os.environ.get("DISPLAY")):
                webbrowser.open(url)
        except Exception:
            pass
            
    threading.Timer(1.0, _safe_open_browser).start()
    uvicorn.run(app, host=host, port=port, log_level="info")


