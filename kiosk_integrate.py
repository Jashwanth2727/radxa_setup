#!/usr/bin/env python3

import asyncio
import builtins
import csv
import glob
import json
import logging
import os
import pwd
import select
import socket
import threading
import time
import urllib.error
import urllib.request
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path

from bleak import BleakClient, BleakScanner
from bleak.args.bluez import BlueZNotifyArgs

try:
    import spidev
    HAS_LEDS = True
except ImportError:
    spidev = None
    HAS_LEDS = False
    print("[warn] spidev not installed — LED indicators disabled")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------
BACKEND_URL          = "https://prod.o-health.in/api/v2/vitals/update"
CLEARVITALS_POLL_URL = "https://prod.o-health.in/api/v2/vitals/latestVitalsForKiosk"
STATUS_URL           = "https://prod.o-health.in/api/v2/vitals/updateStatus"

def _resolve_user_home() -> Path:
    """Return the non-root user's home directory even when run under sudo/systemd."""
    sudo_user = os.environ.get("SUDO_USER")
    if sudo_user and sudo_user != "root":
        try:
            return Path(pwd.getpwnam(sudo_user).pw_dir)
        except KeyError:
            return Path(f"/home/{sudo_user}")
    return Path(f"/home/{socket.gethostname()}") if os.geteuid() == 0 and Path(f"/home/{socket.gethostname()}").is_dir() else Path.home()

KIOSK_ID             = socket.gethostname()
HOME_DIR             = _resolve_user_home()
SPOOL_DIR            = HOME_DIR / "vitals_spool"
LOG_DIR              = HOME_DIR / "vitals_logs"
CONSOLE_LOG_PATH     = LOG_DIR / "vitals_kiosk_console.log"
SESSION_CSV_PATH     = LOG_DIR / "vitals_kiosk_sessions.csv"
DOWNLOADS_DIR        = Path(os.environ.get("KIOSK_DOWNLOADS_DIR", str(HOME_DIR / "Downloads")))
DOWNLOADS_LOG_PATH   = DOWNLOADS_DIR / "logsuser.txt"
DOWNLOADS_CSV_PATH   = DOWNLOADS_DIR / "logs.csv"

PUSH_TIMEOUT                 = 10
PUSH_RETRIES                 = 2
PUSH_RETRY_DELAY             = 5
CONNECT_TIMEOUT              = 30
BP_POWERON_SETTLE_SECS       = 2.0  # wait after the cuff starts advertising before the 1st connect (was 1.0)
BP_CONNECT_TIMEOUT           = 20   # per attempt (3 attempts); a good connect takes ~4 s. Holds the adapter, so the
                                   # thermometer waits at most this long behind a BP attempt (was 15)
POLL_INTERVAL_SECS           = 15
POLL_TIMEOUT_SECS            = 8
BP_MEASURE_TIMEOUT           = 90
SPO2_MEASURE_TIMEOUT         = 90
SPO2_MIN_VALID               = 70
SPO2_STABLE_COUNT            = 3
PATIENT_IDLE_PRINT_EVERY     = 60
GLUC_ON_SECS                 = 10
LOCKOUT_SECS                 = 180
BLE_DEBUG_LOG                = False

# Session state machine
SESSION_IDLE_SECS            = 120  # end the session this long after the last sensor activity
BLE_ON_FRESH_SECS            = 3    # a BLE sensor counts as "on" if advertised within this window
BLE_REARM_GAP_SECS           = 8    # after a reading, BLE sensor must go silent this long before the NEXT patient can use it
CAPTURE_RETRY_SECS           = 3    # a capture that got no reading may retry after this delay
CAPTURE_MAX_FAILS            = 2    # failed attempts per sensor per patient before waiting for a power-cycle
SPO2_REARM_FINGER_OUT_SECS   = 3    # finger out this long before SpO2 can be re-read
SPO2_BOOT_IGNORE_SECS        = 10   # ignore the oximeter's first USB connect right after boot
SENSORS                      = ("bp", "spo2", "temp")

BP_ALLOWED_MAC   = "FF:FF:11:7F:D1:54"
GLUC_ALLOWED_MAC = "EC:09:C9:09:A3:3F"
# SpO2 is the USB CMS50E (see "SpO2 — Contec CMS50E over USB HID" below), no MAC.

BP_NAME_HINTS    = ["JPD", "BPM", "TRACKY"]
GLUC_NAME_HINTS  = ["METER+", "METER"]

BP_NOTIFY        = "0000fff1-0000-1000-8000-00805f9b34fb"
NOTIFY_ARGS      = BlueZNotifyArgs(use_start_notify=True)

NULL_BP   = {"sys": None, "dia": None, "pul": None}
NULL_SPO2 = {"spo2": None, "pr": None, "pi": None}
NULL_TEMP = {"ambient_c": None, "object_c": None, "object_c_raw": None,
             "display_source": None, "samples": None}

TEMP_SERVICE_UUID        = "0000fff0-0000-1000-8000-00805f9b34fb"
TEMP_NOTIFY_UUID         = "0000fff3-0000-1000-8000-00805f9b34fb"
TEMP_ALLOWED_MAC         = "FF:FF:11:70:78:38"   # My Thermometer
TEMP_NAME_HINTS          = ["THERMOMETER", "MY THERMOMETER"]
TEMP_BLE_CONNECT_TIMEOUT = 20      # a good connect takes ~7 s; was 60, which could block BP for a minute
TEMP_BLE_MEASURE_TIMEOUT = 90

# Local Socket.IO link to the VAD daemon's server on 127.0.0.1:8790 (vitals_local_socket.py)
LOCAL_SOCK = None

def _local_publish(event: str, payload: dict):
    if LOCAL_SOCK is None:
        return
    try:
        LOCAL_SOCK.publish(event, payload)
    except Exception as e:
        print(f"  [LocalSock] publish {event} failed (non-fatal): {type(e).__name__}: {e}")

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

LOG_DIR.mkdir(parents=True, exist_ok=True)
DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
_console_log_fh   = open(CONSOLE_LOG_PATH,   "a", buffering=1, encoding="utf-8")
_downloads_log_fh = open(DOWNLOADS_LOG_PATH, "a", buffering=1, encoding="utf-8")

_builtin_print = builtins.print

def _logging_print(*args, **kwargs):
    try:
        text = " ".join(str(a) for a in args)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        for line in text.splitlines() or [""]:
            entry = f"[{ts}] {line}\n"
            _builtin_print(f"[{ts}] {line}", **{k: v for k, v in kwargs.items() if k != "end"})
            _console_log_fh.write(entry)
            _downloads_log_fh.write(entry)
    except Exception:
        _builtin_print(*args, **kwargs)

print = _logging_print

def log_session_divider():
    sep = "=" * 70
    try:
        _console_log_fh.write(f"\n{sep}\n")
        _downloads_log_fh.write(f"\n{sep}\n")
    except Exception:
        pass

CSV_FIELDNAMES = [
    "patient_seq", "session_start", "session_end", "duration_secs", "trigger",
    "bp_sys", "bp_dia", "bp_pul",
    "spo2_pct", "spo2_pr", "spo2_pi",
    "temp_ambient_f", "temp_object_f", "temp_display_source",
    "pushed_ok",
]

def _ensure_csv_header():
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if not SESSION_CSV_PATH.exists():
        with open(SESSION_CSV_PATH, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(CSV_FIELDNAMES)

def _ensure_downloads_csv_header():
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    if not DOWNLOADS_CSV_PATH.exists():
        with open(DOWNLOADS_CSV_PATH, "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(CSV_FIELDNAMES)

def log_session_csv_row(patient_num, started_at, ended_at, trigger_kind,
                         bp_result, spo2_result, temp_result, pushed_ok):
    duration = (ended_at - started_at).total_seconds()
    row = [
        patient_num,
        started_at.strftime("%Y-%m-%d %H:%M:%S"),
        ended_at.strftime("%Y-%m-%d %H:%M:%S"),
        f"{duration:.1f}",
        trigger_kind,
        bp_result.get("sys") if bp_result else "",
        bp_result.get("dia") if bp_result else "",
        bp_result.get("pul") if bp_result else "",
        spo2_result.get("spo2") if spo2_result else "",
        spo2_result.get("pr") if spo2_result else "",
        spo2_result.get("pi") if spo2_result else "",
        temp_result.get("ambient_c") if temp_result else "",
        temp_result.get("object_c") if temp_result else "",
        temp_result.get("display_source") if temp_result else "",
        "OK" if pushed_ok else "FAILED/SPOOLED",
    ]
    try:
        _ensure_csv_header()
        with open(SESSION_CSV_PATH, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(row)
    except Exception as e:
        _builtin_print(f"  [log] CSV row write failed: {type(e).__name__}: {e}")
    try:
        _ensure_downloads_csv_header()
        with open(DOWNLOADS_CSV_PATH, "a", newline="", encoding="utf-8") as f:
            csv.writer(f).writerow(row)
    except Exception as e:
        _builtin_print(f"  [log] Downloads CSV row write failed: {type(e).__name__}: {e}")

# ---------------------------------------------------------------------------
# Async helpers
# ---------------------------------------------------------------------------

_bg_tasks: set = set()

def _track(coro):
    task = asyncio.create_task(coro)
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)
    return task

_ble_adapter_lock  = asyncio.Lock()

async def _quick_disconnect(client):
    try:
        async with _ble_adapter_lock:
            await asyncio.wait_for(client.disconnect(), timeout=1.5)
    except Exception:
        pass

async def _trust_ble_device(mac: str):
    """Mark device trusted in BlueZ so its D-Bus object is never purged between scans."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "bluetoothctl", "trust", mac,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass

async def _clear_bluez_pending(mac: str):
    """Force BlueZ to drop any stuck/InProgress connection state for mac."""
    try:
        proc = await asyncio.create_subprocess_exec(
            "bluetoothctl", "disconnect", mac,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass

# ---------------------------------------------------------------------------
# Status update
# ---------------------------------------------------------------------------

_status_state = {
    "bp":   {"start": False, "stop": False},
    "spo2": {"start": False, "stop": False},
    "temp": {"start": False, "stop": False},
}

def _reset_status_state():
    for sensor in _status_state:
        _status_state[sensor]["start"] = False
        _status_state[sensor]["stop"]  = False

def update_status(sensor: str, event: str):
    if sensor not in _status_state or event not in ("start", "stop"):
        return
    opposite = "stop" if event == "start" else "start"
    _status_state[sensor][event] = True
    _status_state[sensor][opposite] = False
    payload = {
        "kiosk_id": KIOSK_ID,
        "bp":   dict(_status_state["bp"]),
        "spo2": dict(_status_state["spo2"]),
        "temp": dict(_status_state["temp"]),
    }
    print(f"  [Status] updateStatus -> {sensor}:{event}")
    _track(_fire_status(payload))
    _local_publish("vitals_status", payload)

async def _fire_status(payload: dict):
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        STATUS_URL, data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        await asyncio.to_thread(lambda: urllib.request.urlopen(req, timeout=5))
    except Exception as e:
        print(f"  [Status] POST failed (non-fatal): {type(e).__name__}: {e}")

# ---------------------------------------------------------------------------
# Non-blocking HTTP
# ---------------------------------------------------------------------------

def _push_once(record) -> bool:
    body = json.dumps(record).encode("utf-8")
    req  = urllib.request.Request(
        BACKEND_URL, data=body,
        headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=PUSH_TIMEOUT) as resp:
            print(f"  Backend response: HTTP {resp.status}")
            return 200 <= resp.status < 300
    except Exception as e:
        print(f"  Push failed: {type(e).__name__}: {e}")
        return False

async def _push_once_async(record) -> bool:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _push_once, record)

def _check_clearvitals_sync() -> bool:
    body = json.dumps({"kiosk_id": KIOSK_ID}).encode("utf-8")
    req = urllib.request.Request(
        CLEARVITALS_POLL_URL, data=body,
        headers={"Content-Type": "application/json"}, method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=POLL_TIMEOUT_SECS) as resp:
            raw = resp.read().decode("utf-8").strip()
            if not raw:
                return False
            data = json.loads(raw)
            return data.get("data") is None
    except urllib.error.HTTPError as e:
        if e.code != 404:
            print(f"  [poll] clearvitals HTTP {e.code} (non-fatal)")
        return False
    except json.JSONDecodeError:
        return False
    except Exception as e:
        print(f"  [poll] clearvitals check error (non-fatal): {type(e).__name__}: {e}")
        return False

async def _check_clearvitals():
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(None, _check_clearvitals_sync)

# ---------------------------------------------------------------------------
# LED controller — Radxa Dragon Q6A dual-SPI NeoPixel edition (spidev)
# ---------------------------------------------------------------------------

# Strip A — Header Pin 5 (SPI6_MOSI / /dev/spidev6.0): LED 0 always OFF + LOGO + GLUC
SPI_BUS_STRIP_A = (6, 0)
LED_COUNT_A     = 5
LED_LOGO        = [1, 2]
LED_GLUC        = [3, 4]

# Strip B — Header Pin 22 (SPI14_MOSI / /dev/spidev14.0): LED 0 always OFF + BP + MIC + SPO2
SPI_BUS_STRIP_B = (14, 0)
LED_COUNT_B     = 7
LED_BP          = [1, 2]
LED_MIC         = [3, 4]
LED_SPO2        = [5, 6]

GREEN = (0, 255, 0)
WHITE = (255, 255, 255)
RED   = (255, 0, 0)
OFF   = (0, 0, 0)

LED_BRIGHTNESS    = 128 / 255
BREATH_FADE_STEPS = 30
BREATH_FADE_DELAY = 0.03
BREATH_HOLD_SECS  = 0.35
ERROR_BLINK_SECS  = 0.45


class NeoPixelSPI_Q6A:
    """Drives WS2812B/NeoPixel strips (GRB) over Linux spidev at 6.4 MHz."""

    def __init__(self, bus: int, device: int, n: int, brightness: float = 1.0):
        dev_path = f"/dev/spidev{bus}.{device}"
        if not os.path.exists(dev_path):
            raise FileNotFoundError(
                f"{dev_path} not found — enable SPI6/SPI14 in 'sudo rsetup' -> Overlays and reboot."
            )
        self.n = n
        self.brightness = max(0.0, min(1.0, brightness))
        self.pixels = [(0, 0, 0)] * n
        self._closed = False

        self.spi = spidev.SpiDev()
        self.spi.open(bus, device)
        self.spi.max_speed_hz = 6400000
        self.spi.mode = 0

    def __setitem__(self, index: int, color):
        self.pixels[index] = color

    def __getitem__(self, index: int):
        return self.pixels[index]

    def fill(self, color):
        self.pixels = [color] * self.n

    def show(self):
        if self._closed:
            return
        tx = bytearray()

        for r, g, b in self.pixels:
            r = int(r * self.brightness)
            g = int(g * self.brightness)
            b = int(b * self.brightness)

            for channel in (g, r, b):
                for bit in range(7, -1, -1):
                    tx.append(0xF0 if (channel & (1 << bit)) else 0xC0)

        # WS2812 reset/latch time
        tx.extend([0x00] * 80)
        self.spi.xfer3(list(tx))

    def off(self):
        if self._closed:
            return
        self.fill((0, 0, 0))
        for _ in range(5):
            self.show()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.spi.close()
        except Exception:
            pass


class LEDState(Enum):
    OFF       = "off"
    WAIT_BP   = "wait_bp"
    CAPTURE   = "capture"
    POST_FLOW = "post_flow"
    ERROR     = "error"


class LEDController:
    def __init__(self):
        self.strip_a = None   # Pin 5  (SPI6  / /dev/spidev6.0)
        self.strip_b = None   # Pin 22 (SPI14 / /dev/spidev14.0)
        self.state = LEDState.OFF
        self._state_started = time.monotonic()
        self._stop = False
        self._bp_active = False
        self._spo2_active = False
        self._spo2_in_wait = False
        self._gluc_active = False
        if not HAS_LEDS:
            print("[warn] LED libraries unavailable — LED indicators disabled")
            return
        try:
            self.strip_a = NeoPixelSPI_Q6A(
                bus=SPI_BUS_STRIP_A[0],
                device=SPI_BUS_STRIP_A[1],
                n=LED_COUNT_A,
                brightness=LED_BRIGHTNESS,
            )
            self.strip_a.off()
            print(f"  ✓ LED strip A (/dev/spidev{SPI_BUS_STRIP_A[0]}.{SPI_BUS_STRIP_A[1]} / Pin 5 SPI6_MOSI, 5 LEDs / LED 0 OFF) online.")
        except Exception as e:
            print(f"  [warn] LED strip A init failed: {e}")
            self.strip_a = None
        try:
            self.strip_b = NeoPixelSPI_Q6A(
                bus=SPI_BUS_STRIP_B[0],
                device=SPI_BUS_STRIP_B[1],
                n=LED_COUNT_B,
                brightness=LED_BRIGHTNESS,
            )
            self.strip_b.off()
            print(f"  ✓ LED strip B (/dev/spidev{SPI_BUS_STRIP_B[0]}.{SPI_BUS_STRIP_B[1]} / Pin 22 SPI14_MOSI, 7 LEDs / LED 0 OFF) online.")
        except Exception as e:
            print(f"  [warn] LED strip B init failed: {e}")
            self.strip_b = None
        self._all_off()
        self._set_pixels(self.strip_a, LED_LOGO, WHITE)
        self._show()

    @property
    def strip(self):
        return self.strip_a or self.strip_b

    def _all_off(self):
        if not self.strip:
            return
        self._fill_all(OFF)
        self._show()

    def _fill_all(self, color):
        for strip in (self.strip_a, self.strip_b):
            if strip:
                strip.fill(color)

    def _set_pixels(self, strip, leds, color):
        if not strip:
            return
        for index in leds:
            strip[index] = color

    def _show(self):
        if self._stop:
            return
        if self.strip_a is not None:
            self.strip_a[0] = OFF
        if self.strip_b is not None:
            self.strip_b[0] = OFF
        for strip in (self.strip_a, self.strip_b):
            if strip and not getattr(strip, "_closed", False):
                try:
                    strip.show()
                except Exception as e:
                    print(f"  [warn] LED show error: {e}")

    @staticmethod
    def _scale(color, factor):
        factor = max(0.0, min(1.0, factor))
        return tuple(int(channel * factor) for channel in color)

    @staticmethod
    def _breath_factor(elapsed):
        fade_duration = BREATH_FADE_STEPS * BREATH_FADE_DELAY
        cycle = (2 * fade_duration) + (2 * BREATH_HOLD_SECS)
        t = elapsed % cycle
        if t < fade_duration:
            return t / fade_duration
        t -= fade_duration
        if t < BREATH_HOLD_SECS:
            return 1.0
        t -= BREATH_HOLD_SECS
        if t < fade_duration:
            return 1.0 - (t / fade_duration)
        return 0.0

    def set_state(self, new_state: LEDState):
        if self.state == new_state:
            return
        print(f"  [LED] {self.state.value} -> {new_state.value}")
        self.state = new_state
        self._state_started = time.monotonic()
        if new_state in (LEDState.OFF, LEDState.ERROR, LEDState.POST_FLOW):
            self._bp_active = False
            self._spo2_active = False
            self._gluc_active = False
        if new_state != LEDState.WAIT_BP:
            self._spo2_in_wait = False

    def set_bp_active(self, active: bool):
        if self._bp_active != active:
            self._bp_active = active
            print(f"  [LED] BP LEDs (B 1-2) -> {'ACTIVE' if active else 'OFF'}")

    def set_spo2_active(self, active: bool):
        if self._spo2_active != active:
            self._spo2_active = active
            print(f"  [LED] SpO2 LEDs (B 5-6) -> {'ACTIVE' if active else 'OFF'}")

    def set_spo2_in_wait(self, active: bool):
        if self._spo2_in_wait != active:
            self._spo2_in_wait = active
            print(f"  [LED] SpO2 wait-breathe -> {'ON' if active else 'OFF'}")

    def set_gluc_active(self, active: bool):
        if self._gluc_active != active:
            self._gluc_active = active
            print(f"  [LED] Gluc/Temp LEDs (A 3-4) -> {'ACTIVE' if active else 'OFF'}")

    async def run(self):
        if not self.strip:
            return
        try:
            while not self._stop:
                self._render()
                await asyncio.sleep(BREATH_FADE_DELAY)
        finally:
            if not self._stop:
                self._all_off()

    def _render(self):
        if not self.strip or self._stop:
            return
        elapsed = time.monotonic() - self._state_started
        self._fill_all(OFF)
        self._set_pixels(self.strip_a, LED_LOGO, WHITE)

        # Reliable Strip A handling for Gluc/Temp LEDs
        if self._gluc_active:
            breath = self._breath_factor(elapsed)
            self._set_pixels(self.strip_a, LED_GLUC, self._scale(GREEN, breath))

        if self.state == LEDState.WAIT_BP:
            breath = self._breath_factor(elapsed)
            self._set_pixels(self.strip_b, LED_BP, self._scale(GREEN, breath))
            if self._spo2_in_wait:
                self._set_pixels(self.strip_b, LED_SPO2, self._scale(GREEN, breath))
        elif self.state == LEDState.CAPTURE:
            breath = self._breath_factor(elapsed)
            if self._bp_active:
                self._set_pixels(self.strip_b, LED_BP, self._scale(GREEN, breath))
            if self._spo2_active:
                self._set_pixels(self.strip_b, LED_SPO2, self._scale(GREEN, breath))
        elif self.state == LEDState.POST_FLOW:
            if elapsed < LOCKOUT_SECS:
                self._set_pixels(self.strip_b, LED_MIC, GREEN)
        elif self.state == LEDState.ERROR:
            if int(elapsed / ERROR_BLINK_SECS) % 2 == 0:
                self._set_pixels(self.strip_a, LED_GLUC, RED)
                self._set_pixels(self.strip_b, LED_BP + LED_MIC + LED_SPO2, RED)
        if self.strip_a is not None:
            self.strip_a[0] = OFF
        if self.strip_b is not None:
            self.strip_b[0] = OFF
        self._show()

    def shutdown(self):
        self._stop = True
        for s in (self.strip_a, self.strip_b):
            if s is not None:
                try:
                    s.off()
                    s.close()
                except Exception:
                    pass

# ---------------------------------------------------------------------------
# BLE watcher — one continuous scan; sensors are "on" while they advertise
# ---------------------------------------------------------------------------

def _normalize_mac(addr):
    return (addr or "").strip().upper()


class BleWatcher:
    def __init__(self, macs):
        self.macs = {_normalize_mac(m) for m in macs}
        self.last_seen = {m: 0.0 for m in self.macs}
        self.devices = {}
        self._scanner = None
        self._scanning = False

    def _on_adv(self, device, adv):
        mac = _normalize_mac(device.address)
        if BLE_DEBUG_LOG:
            print(f"  [BLE seen] {device.name or '(unnamed)'} @ {mac}")
        if mac in self.macs:
            self.last_seen[mac] = time.monotonic()
            self.devices[mac] = device

    def _make_scanner(self):
        try:
            from bleak.args.bluez import BlueZScannerArgs
            return BleakScanner(detection_callback=self._on_adv,
                                bluez=BlueZScannerArgs(filters={"DuplicateData": True}))
        except Exception:
            return BleakScanner(detection_callback=self._on_adv)

    async def start_scan(self):
        if self._scanning:
            return
        try:
            if self._scanner is None:
                self._scanner = self._make_scanner()
            await self._scanner.start()
            self._scanning = True
        except Exception as e:
            print(f"  [BLE] Scan start failed: {type(e).__name__}: {e}")
            self._scanner = None

    async def stop_scan(self):
        if not self._scanning:
            return
        try:
            await self._scanner.stop()
        except Exception:
            pass
        self._scanning = False

    async def keep_scanning(self):
        """Restart the scan if it fails; runs forever."""
        while True:
            if not self._scanning and not _ble_adapter_lock.locked():
                await self.start_scan()
            await asyncio.sleep(2)

    def touch(self, mac):
        self.last_seen[_normalize_mac(mac)] = time.monotonic()

    def is_on(self, mac):
        return time.monotonic() - self.last_seen[_normalize_mac(mac)] < BLE_ON_FRESH_SECS

    def silent_for(self, mac):
        return time.monotonic() - self.last_seen[_normalize_mac(mac)]

    def device(self, mac):
        return self.devices.get(_normalize_mac(mac))


BLE = BleWatcher([BP_ALLOWED_MAC, TEMP_ALLOWED_MAC])


_ble_holder = None   # (who, monotonic since) while ble_exclusive() holds the adapter


@asynccontextmanager
async def ble_exclusive(who="?"):
    """Serialise BLE connects and pause scanning while connecting (more reliable on BlueZ).
    asyncio.Lock is first-come-first-served: a thermometer that asks while a BP attempt runs gets the adapter
    right after that attempt, before BP's next attempt."""
    global _ble_holder
    t0 = time.monotonic()
    if _ble_adapter_lock.locked() and _ble_holder:
        print(f"  [BLE] {who}: waiting for the adapter ({_ble_holder[0]} has it for "
              f"{t0 - _ble_holder[1]:.1f}s)")
    async with _ble_adapter_lock:
        waited = time.monotonic() - t0
        if waited >= 0.5:
            print(f"  [BLE] {who}: got the adapter after {waited:.1f}s")
        _ble_holder = (who, time.monotonic())
        try:
            yield
        finally:
            _ble_holder = None

# ---------------------------------------------------------------------------
# BP Session
# ---------------------------------------------------------------------------

class BPSession:
    def __init__(self, leds=None):
        self.result = None
        self.done = asyncio.Event()
        self.leds = leds
        self._debug_frames = 0

    def on_notify(self, _, data):
        if self.done.is_set():
            return
        if self._debug_frames < 20:
            print(f"  [BP raw] {bytes(data).hex()}")
            self._debug_frames += 1
        if (len(data) == 8
                and data[0] == 0xFD and data[1] == 0xFD and data[2] == 0xFC
                and data[-2:] == b'\x0D\x0A'):
            self.result = {"sys": data[3], "dia": data[4], "pul": data[5]}
            print(f"  ✓ BP: {data[3]}/{data[4]} mmHg, pulse {data[5]}")
            update_status("bp", "stop")
            self.done.set()

    async def run(self, device):
        if not device:
            print("  [BP] No BP device available — skipping BP.")
            return None

        client = BleakClient(device, timeout=BP_CONNECT_TIMEOUT)
        all_notify_tasks = []
        watcher_task = None
        max_retries = 5

        async def _subscribe_with_retries():
            attempt = 0
            while attempt < max_retries and not self.done.is_set():
                attempt += 1
                async with _ble_adapter_lock:
                    t = asyncio.create_task(client.start_notify(BP_NOTIFY, self.on_notify, bluez=NOTIFY_ARGS))
                    all_notify_tasks.append(t)
                    done_set, _ = await asyncio.wait([t], timeout=3.0)

                if self.done.is_set():
                    return
                if done_set:
                    exc = t.exception()
                    if exc:
                        print(f"  [BP] start_notify attempt {attempt} failed: {type(exc).__name__}: {exc}")
                        continue
                    print(f"  [BP] Notify subscribed ✓ (attempt {attempt})")
                    if self.leds:
                        self.leds.set_bp_active(True)
                    return
                else:
                    try:
                        await t
                        print(f"  [BP] Notify subscribed ✓ (attempt {attempt}, late)")
                        if self.leds:
                            self.leds.set_bp_active(True)
                        return
                    except Exception:
                        if self.done.is_set():
                            return
                        continue

            if not self.done.is_set() and attempt >= max_retries:
                print(f"  [BP] Gave up resubscribing after {max_retries} attempts.")

        try:
            update_status("bp", "start")
            await asyncio.sleep(BP_POWERON_SETTLE_SECS)  # let the JPD cuff finish booting its GATT server
            connected = False
            for conn_attempt in range(1, 4):
                if conn_attempt > 1:
                    BLE.last_seen[_normalize_mac(device.address)] = 0.0
                    wait_until = time.monotonic() + 6.0
                    while time.monotonic() < wait_until:
                        if BLE.is_on(device.address):
                            break
                        await asyncio.sleep(0.25)
                    fresh = BLE.device(device.address)
                    client = BleakClient(fresh or device.address, timeout=BP_CONNECT_TIMEOUT)
                t_try = time.monotonic()
                try:
                    async with ble_exclusive(f"bp connect {conn_attempt}/3"):
                        await client.connect()
                    connected = True
                    print(f"  [BP] Connect attempt {conn_attempt}/3 OK after {time.monotonic() - t_try:.1f}s")
                    break
                except (asyncio.TimeoutError, TimeoutError, Exception) as conn_err:
                    print(f"  [BP] Connect attempt {conn_attempt}/3 failed after {time.monotonic() - t_try:.1f}s: "
                          f"{type(conn_err).__name__}: {conn_err}")
                    await _quick_disconnect(client)
                    await _clear_bluez_pending(device.address)   # drop a half-open connection in BlueZ
                    await asyncio.sleep(1.0)
            if not connected:
                raise TimeoutError("BP connect failed after 3 attempts")
            print("  [BP] Connected ✓")
            await asyncio.sleep(0.5)
            watcher_task = asyncio.create_task(_subscribe_with_retries())

            if self.done.is_set():
                print("  [BP] Value captured during subscription — done.")
            else:
                print(f"  [BP] Measurement timer started ({BP_MEASURE_TIMEOUT}s)")
                print(f"  Press START on the BP cuff. ({BP_MEASURE_TIMEOUT}s to complete)")
                try:
                    await asyncio.wait_for(self.done.wait(), timeout=BP_MEASURE_TIMEOUT)
                except asyncio.TimeoutError:
                    print(f"  [BP] Measurement timed out after {BP_MEASURE_TIMEOUT}s — skipping BP.")
        except Exception as e:
            print(f"  [BP] Connection/measurement failed: {type(e).__name__}: {e}")
        finally:
            if watcher_task and not watcher_task.done():
                watcher_task.cancel()
            for t in all_notify_tasks:
                if not t.done():
                    t.cancel()
                else:
                    try:
                        t.result()
                    except Exception:
                        pass
            if self.result is None:
                update_status("bp", "stop")
            _track(_quick_disconnect(client))
            if self.leds:
                self.leds.set_bp_active(False)
        return self.result

# ---------------------------------------------------------------------------
# SpO2 — Contec CMS50E over USB HID (28e9:028a), replaces the BLE YK-80B
# ---------------------------------------------------------------------------

SPO2_READINGS        = 5      # valid 1 Hz readings to collect; the last one is reported
SPO2_FINGER_WAIT     = 90     # oximeter on but no finger: wait this long before giving up
USB_OXI_VID, USB_OXI_PID = 0x28E9, 0x028A
USB_OXI_REPORT_LEN   = 64


def _spo2_valid(spo2, pr):
    return SPO2_MIN_VALID <= spo2 <= 100 and 30 <= pr <= 250


def _oxi_ck(data):
    return sum(data) & 0x7F


def _oxi_cmd(*b):
    return bytes(b) + bytes([_oxi_ck(b)])


OXI_CMD_STOP      = bytes([0x7D, 0x81, 0xA7] + [0x80] * 6 + [0x7D, 0x81, 0xA2] + [0x80] * 6)
OXI_CMD_INIT0     = bytes([0x82, 0x02])
OXI_CMD_INIT1     = bytes([0x80, 0x00])
OXI_CMD_USER      = _oxi_cmd(0x8E, 0x03)
OXI_CMD_MODEL     = _oxi_cmd(0x81)
OXI_CMD_LIVE_WAVE = _oxi_cmd(0x9B, 0x00)
OXI_CMD_LIVE_MEAS = _oxi_cmd(0x9B, 0x01)
OXI_CMD_PING      = _oxi_cmd(0x9A)


class UsbOximeter:
    """Streams the USB oximeter continuously in a background thread."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stop = False
        self.connected = False
        self.seq = 0
        self.on_count = 0
        self.latest = None
        self._last_finger_t = 0.0
        self.last_valid_t = 0.0
        self._thread = threading.Thread(target=self._run, name="usb-oximeter", daemon=True)

    def start(self):
        self._thread.start()

    def stop(self):
        self._stop = True

    def is_on_since(self, base_count):
        with self._lock:
            powered_on = self.connected and self.on_count != base_count
        return powered_on or self.finger_in()

    def reading_valid(self, within=2.5):
        with self._lock:
            return self.connected and time.monotonic() - self.last_valid_t < within

    def finger_in(self, within=2.0):
        with self._lock:
            return self.connected and time.monotonic() - self._last_finger_t < within

    def snapshot(self):
        with self._lock:
            return self.seq, self.latest

    @staticmethod
    def _find_hidraw():
        want = f"HID_ID=0003:{USB_OXI_VID:08X}:{USB_OXI_PID:08X}"
        for dev in sorted(glob.glob("/sys/class/hidraw/hidraw*")):
            try:
                with open(os.path.join(dev, "device", "uevent")) as f:
                    if want in f.read().upper():
                        return "/dev/" + os.path.basename(dev)
            except OSError:
                pass
        return None

    @staticmethod
    def _write(fd, data):
        os.write(fd, b"\x00" + bytes(data).ljust(USB_OXI_REPORT_LEN, b"\x00"))

    @staticmethod
    def _read(fd, timeout):
        r, _, _ = select.select([fd], [], [], timeout)
        if not r:
            return None
        try:
            return os.read(fd, USB_OXI_REPORT_LEN)
        except BlockingIOError:
            return None

    def _drain(self, fd):
        while self._read(fd, 0.05) is not None:
            pass

    def _exchange(self, fd, cmd, first, timeout=2.0):
        self._drain(fd)
        self._write(fd, cmd)
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            r = self._read(fd, 0.5)
            if r and r[0] == first:
                return r
        return None

    def _start_live(self, fd):
        self._drain(fd)
        self._write(fd, OXI_CMD_LIVE_WAVE)
        self._write(fd, OXI_CMD_LIVE_MEAS)

    def _handle_report(self, rep):
        got = False
        i = 0
        while i + 1 < len(rep) and rep[i] == 0xEB:
            kind = rep[i + 1]
            n = 6 if kind == 0x00 else 8 if kind == 0x01 else 3 if kind == 0x7F else 0
            if not n or i + n > len(rep):
                break
            m = rep[i:i + n]
            i += n
            if _oxi_ck(m[:-1]) != m[-1]:
                continue
            got = True
            if kind == 0x00:
                if m[4] != 0x60:
                    with self._lock:
                        self._last_finger_t = time.monotonic()
            elif kind == 0x01:
                spo2 = m[4]
                pr = m[3] + (0x80 if m[2] & 0x02 else 0)
                pi = None if m[5] == 0x7F else round((m[5] + (m[6] << 7)) / 100, 2)
                with self._lock:
                    self.seq += 1
                    self.latest = (spo2, pr, pi)
                    if _spo2_valid(spo2, pr):
                        self.last_valid_t = time.monotonic()
        return got

    def _run(self):
        warned_missing = False
        while not self._stop:
            path = self._find_hidraw()
            if not path:
                if not warned_missing:
                    print("  [SpO2-USB] Oximeter 28e9:028a not found — plug it in / switch it on.")
                    warned_missing = True
                time.sleep(2)
                continue
            fd = None
            try:
                fd = os.open(path, os.O_RDWR | os.O_NONBLOCK)
                if not self._exchange(fd, OXI_CMD_STOP, 0xF0):
                    raise OSError("no answer to stop command")
                self._exchange(fd, OXI_CMD_INIT0, 0xF2)
                self._exchange(fd, OXI_CMD_INIT1, 0xF0)
                self._exchange(fd, OXI_CMD_USER, 0xFE)
                r = self._exchange(fd, OXI_CMD_MODEL, 0xF1)
                model = bytes(r[1:9]).decode("ascii", "replace").strip() if r else "?"
                self._start_live(fd)
                with self._lock:
                    self.connected = True
                    self.on_count += 1
                warned_missing = False
                print(f"  [SpO2-USB] Connected on {path} (model {model}) ✓")
                last_ping = last_data = time.monotonic()
                while not self._stop:
                    now = time.monotonic()
                    if now - last_ping >= 5:
                        self._write(fd, OXI_CMD_PING)
                        last_ping = now
                    if now - last_data > 4:
                        self._start_live(fd)
                        last_data = now
                    rep = self._read(fd, 0.5)
                    if rep and self._handle_report(rep):
                        last_data = time.monotonic()
            except PermissionError:
                print(f"  [SpO2-USB] Permission denied on {path} — run as root or add the udev rule.")
                time.sleep(10)
            except OSError as e:
                print(f"  [SpO2-USB] Device lost ({e}) — reconnecting...")
                time.sleep(2)
            finally:
                with self._lock:
                    self.connected = False
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass


USB_OXI = UsbOximeter()


async def capture_spo2_usb():
    """Collect SPO2_READINGS valid readings that arrive after this call; return the last."""
    readings = []
    if not USB_OXI.reading_valid():
        print(f"  [SpO2] Waiting up to {SPO2_FINGER_WAIT}s for SpO2 data (finger in)...")
        t0 = time.monotonic()
        while not USB_OXI.reading_valid():
            if time.monotonic() - t0 >= SPO2_FINGER_WAIT:
                print("  [SpO2] No SpO2 data — giving up.")
                return None
            await asyncio.sleep(0.25)
    last_seq, _ = USB_OXI.snapshot()
    print(f"  [SpO2] SpO2 data flowing — collecting {SPO2_READINGS} readings ({SPO2_MEASURE_TIMEOUT}s max)")
    start = time.monotonic()
    while time.monotonic() - start < SPO2_MEASURE_TIMEOUT:
        await asyncio.sleep(0.25)
        seq, latest = USB_OXI.snapshot()
        if seq == last_seq or latest is None:
            continue
        last_seq = seq
        spo2, pr, pi = latest
        if not _spo2_valid(spo2, pr):
            continue
        readings.append({"spo2": spo2, "pr": pr, "pi": pi})
        pi_txt = f"{pi:.1f}" if pi is not None else "-"
        print(f"  [SpO2] Reading #{len(readings)}: {spo2}% / PR {pr} / PI {pi_txt}")
        if len(readings) >= SPO2_READINGS:
            last = readings[-1]
            print(f"  ✓ SpO2 (reading #{SPO2_READINGS}): {last['spo2']}% / PR {last['pr']} / PI {pi_txt}")
            return last
    print(f"  [SpO2] Timeout after {SPO2_MEASURE_TIMEOUT}s ({len(readings)} valid readings).")
    return None


class SpO2Session:
    def __init__(self, leds=None):
        self.leds = leds

    async def run(self, device=None):
        if self.leds:
            self.leds.set_spo2_active(True)
        update_status("spo2", "start")
        result = None
        try:
            result = await capture_spo2_usb()
        except Exception as e:
            print(f"  [SpO2] Measurement failed: {type(e).__name__}: {e}")
        finally:
            update_status("spo2", "stop")
            if self.leds:
                self.leds.set_spo2_active(False)
        return result

# ---------------------------------------------------------------------------
# Temperature sensor
# ---------------------------------------------------------------------------

class TempSession:
    def __init__(self, leds=None):
        self.leds = leds
        self._celsius = None
        self._done = asyncio.Event()

    def _on_notify(self, _handle, data: bytearray):
        if self._done.is_set():
            return
        if len(data) == 5 and data[0] == 0xAA and data[1] == 0x33:
            try:
                raw_value = int.from_bytes(data[2:4], byteorder="big", signed=False)
                self._celsius = raw_value / 100.0
                self._done.set()
            except Exception as e:
                print(f"  [Temp BLE parse error] {e}")

    async def run(self, device):
        update_status("temp", "start")
        if self.leds:
            self.leds.set_gluc_active(True)
        client = None
        try:
            print(f"  [Temp] Connecting to {device.name or device.address}...")
            client = BleakClient(device, timeout=TEMP_BLE_CONNECT_TIMEOUT)
            async with ble_exclusive("temp connect"):
                await client.connect()
            await client.start_notify(TEMP_NOTIFY_UUID, self._on_notify, bluez=NOTIFY_ARGS)
            print(f"  [Temp] Waiting up to {TEMP_BLE_MEASURE_TIMEOUT}s — take a forehead measurement NOW...")
            try:
                await asyncio.wait_for(self._done.wait(), timeout=TEMP_BLE_MEASURE_TIMEOUT)
            except asyncio.TimeoutError:
                print("  [Temp] Timeout — no packet received.")
            try:
                await client.stop_notify(TEMP_NOTIFY_UUID)
            except Exception:
                pass
        except Exception as e:
            print(f"  [Temp] BLE failed: {type(e).__name__}: {e}")
        finally:
            update_status("temp", "stop")
            if client:
                _track(_quick_disconnect(client))
            if self.leds:
                self.leds.set_gluc_active(False)

        if self._celsius is None:
            return None
        celsius = self._celsius
        fahrenheit = round(celsius * 9.0 / 5.0 + 32.0, 2)
        print(f"  Temp: {celsius:.2f}C  ({fahrenheit:.2f}F)  [ble_direct]")
        return {
            "ambient_c": None,
            "object_c": fahrenheit,
            "object_c_raw": fahrenheit,
            "display_source": "ble_direct",
            "samples": 1,
        }

# ---------------------------------------------------------------------------
# Backend push / spool
# ---------------------------------------------------------------------------

async def push_to_backend_with_retry(record):
    total = 1 + PUSH_RETRIES
    for attempt in range(1, total + 1):
        if await _push_once_async(record):
            return True
        if attempt < total:
            await asyncio.sleep(PUSH_RETRY_DELAY)
    return False

async def push_partial(record_base: dict, bp, spo2, temp, partial: bool):
    snapshot = {
        **record_base,
        "bp": bp if bp is not None else NULL_BP,
        "spo2": spo2 if spo2 is not None else NULL_SPO2,
        "temp": temp if temp is not None else NULL_TEMP,
        "partial": partial,
    }
    _local_publish("vitals_update", snapshot)
    if partial:
        _track(_push_once_async(snapshot))
        return None
    else:
        pushed = await push_to_backend_with_retry(snapshot)
        if not pushed:
            spool_to_disk(snapshot)
        return pushed

def spool_to_disk(record):
    SPOOL_DIR.mkdir(parents=True, exist_ok=True)
    path = SPOOL_DIR / f"vitals_{int(time.time())}.json"
    path.write_text(json.dumps(record, indent=2))

async def drain_spool():
    if not SPOOL_DIR.exists():
        return
    loop = asyncio.get_running_loop()
    for f in sorted(SPOOL_DIR.glob("vitals_*.json")):
        try:
            record = json.loads(f.read_text().strip())
            if await loop.run_in_executor(None, _push_once, record):
                f.unlink()
            else:
                break
        except Exception:
            pass

async def poll_for_clearvitals(skip_event: asyncio.Event) -> None:
    while not skip_event.is_set():
        await asyncio.sleep(POLL_INTERVAL_SECS)
        if skip_event.is_set():
            return
        if await _check_clearvitals():
            skip_event.set()
            return

# ---------------------------------------------------------------------------
# Session state machine
# ---------------------------------------------------------------------------

class SessionState(Enum):
    IDLE    = "idle"
    ACTIVE  = "active"
    LOCKOUT = "lockout"


class Kiosk:
    def __init__(self, leds):
        self.leds = leds
        self.state = SessionState.IDLE
        self.events = asyncio.Queue()
        self.busy = set()
        self.patient_num = 0
        self._reset_session()

    def _reset_session(self):
        self.results = {k: None for k in SENSORS}
        self.trigger = None
        self.started_at = None
        self.last_activity = time.monotonic()
        self.record_base = None
        self.partial_pushes = []

    @property
    def accepting(self):
        return self.state in (SessionState.IDLE, SessionState.ACTIVE)

    def needs(self, sensor):
        return self.accepting and not (self.state == SessionState.ACTIVE and self.results[sensor])

    def sensor_on(self, sensor):
        self.busy.add(sensor)
        self.events.put_nowait(("on", sensor, None))

    def sensor_done(self, sensor, result):
        self.busy.discard(sensor)
        self.events.put_nowait(("done", sensor, result))

    def _open_session(self, trigger):
        self.patient_num += 1
        self._reset_session()
        self.state = SessionState.ACTIVE
        self.trigger = trigger
        self.started_at = datetime.now()
        self.record_base = {
            "kiosk_id": KIOSK_ID,
            "patient_seq": self.patient_num,
            "ts": datetime.now(timezone.utc).isoformat(),
        }
        self.leds.set_state(LEDState.CAPTURE)
        print(f"\n{'#' * 60}")
        print(f"# PATIENT #{self.patient_num} @ {self.started_at.strftime('%Y-%m-%d %H:%M:%S')}")
        print(f"# Trigger: {trigger.upper()}  — waiting for the other sensors (ends when all 3 are read or {SESSION_IDLE_SECS}s idle)")
        print("#" * 60)

    def _handle(self, kind, sensor, result):
        if kind == "on":
            if not self.accepting:
                return
            if self.state == SessionState.IDLE:
                self._open_session(sensor)
            if self.state == SessionState.ACTIVE:
                print(f"  [SM] {sensor.upper()} on — capturing")
                self.last_activity = time.monotonic()
        elif kind == "done":
            if self.state != SessionState.ACTIVE:
                if result:
                    print(f"  [SM] {sensor.upper()} result arrived outside a session — ignored")
                return
            self.last_activity = time.monotonic()
            if result:
                self.results[sensor] = result
                print(f"  [SM] {sensor.upper()} done — not read again this session")
                self.partial_pushes.append(_track(push_partial(
                    self.record_base, bp=self.results["bp"],
                    spo2=self.results["spo2"], temp=self.results["temp"], partial=True)))
            got = [k for k in SENSORS if self.results[k]]
            missing = [k for k in SENSORS if not self.results[k]]
            print(f"  [SM] have: {', '.join(got) or 'none'} | waiting: {', '.join(missing) or 'none'}")

    def _should_close(self):
        if self.state != SessionState.ACTIVE or self.busy:
            return False
        if all(self.results[k] for k in SENSORS):
            print("  [SM] All sensors read — closing session")
            return True
        if time.monotonic() - self.last_activity >= SESSION_IDLE_SECS:
            print(f"  [SM] {SESSION_IDLE_SECS}s with no sensor activity — closing session")
            return True
        return False

    async def _close_session(self):
        self.state = SessionState.LOCKOUT
        r = self.results
        if self.partial_pushes:
            await asyncio.gather(*self.partial_pushes, return_exceptions=True)
        print("\n=== Final Push ===")
        print(json.dumps({**self.record_base,
                          "bp": r["bp"] or NULL_BP,
                          "spo2": r["spo2"] or NULL_SPO2,
                          "temp": r["temp"] or NULL_TEMP}, indent=2))
        pushed_ok = await push_partial(self.record_base, bp=r["bp"], spo2=r["spo2"],
                                       temp=r["temp"], partial=False)
        log_session_csv_row(self.patient_num, self.started_at, datetime.now(), self.trigger.upper(),
                            r["bp"], r["spo2"], r["temp"], pushed_ok)

        self.leds.set_state(LEDState.POST_FLOW)
        skip_event = asyncio.Event()
        poll_task = asyncio.create_task(poll_for_clearvitals(skip_event))
        lockout_task = asyncio.create_task(asyncio.sleep(LOCKOUT_SECS))
        await asyncio.wait([poll_task, lockout_task], return_when=asyncio.FIRST_COMPLETED)
        for t in (poll_task, lockout_task):
            if not t.done():
                t.cancel()

        while not self.events.empty():
            self.events.get_nowait()
        _reset_status_state()
        self._reset_session()
        if LOCAL_SOCK is not None:
            LOCAL_SOCK.new_patient()
        self.state = SessionState.IDLE
        self.leds.set_state(LEDState.WAIT_BP)
        log_session_divider()
        print("  [Lockout] Ended. Ready for next patient.")
        print("\n>>> WAITING FOR PATIENT — switch on any sensor (BP, SpO2, thermometer) <<<\n")

    async def run(self):
        print("\n>>> WAITING FOR PATIENT — switch on any sensor (BP, SpO2, thermometer) <<<\n")
        last_idle_print = time.monotonic()
        while True:
            try:
                kind, sensor, result = await asyncio.wait_for(self.events.get(), timeout=0.25)
                self._handle(kind, sensor, result)
            except asyncio.TimeoutError:
                pass
            if self._should_close():
                await self._close_session()
                last_idle_print = time.monotonic()
            elif self.state == SessionState.IDLE and time.monotonic() - last_idle_print >= PATIENT_IDLE_PRINT_EVERY:
                print("  ... still waiting for a patient")
                last_idle_print = time.monotonic()


# ---------------------------------------------------------------------------
# Sensor workers
# ---------------------------------------------------------------------------

async def _run_capture(kiosk, sensor, coro_factory):
    kiosk.sensor_on(sensor)
    result = None
    try:
        result = await coro_factory()
    except Exception as e:
        print(f"  [{sensor.upper()}] capture failed: {type(e).__name__}: {e}")
    finally:
        kiosk.sensor_done(sensor, result)
    return result


async def ble_sensor_worker(kiosk, sensor, mac, session_cls):
    armed = True
    fails, fails_patient = 0, None
    while True:
        await asyncio.sleep(0.2)
        if not BLE.is_on(mac):
            if BLE.silent_for(mac) >= BLE_REARM_GAP_SECS:
                armed = True
            continue
        if not armed or not kiosk.needs(sensor):
            continue
        device = BLE.device(mac)
        if device is None:
            continue
        armed = False
        result = await _run_capture(kiosk, sensor, lambda: session_cls(leds=kiosk.leds).run(device))
        BLE.touch(mac)
        if not result:
            if fails_patient != kiosk.patient_num:
                fails, fails_patient = 0, kiosk.patient_num
            fails += 1
            if fails < CAPTURE_MAX_FAILS:
                await asyncio.sleep(CAPTURE_RETRY_SECS)
                armed = True
            else:
                print(f"  [{sensor.upper()}] {fails} attempts without a reading — switch it off and on to retry")


async def spo2_worker(kiosk):
    boot = time.monotonic()
    seen_count = USB_OXI.on_count
    armed, pending_on = True, False
    while True:
        await asyncio.sleep(0.2)
        now = time.monotonic()
        if USB_OXI.on_count != seen_count:
            seen_count = USB_OXI.on_count
            if now - boot >= SPO2_BOOT_IGNORE_SECS:
                pending_on, armed = True, True
        valid = USB_OXI.reading_valid()
        if not valid and now - USB_OXI.last_valid_t >= SPO2_REARM_FINGER_OUT_SECS:
            armed = True
        if not (armed and kiosk.needs("spo2") and USB_OXI.connected and (pending_on or valid)):
            continue
        if valid and not pending_on:
            print("  [SpO2] SpO2 data detected without spo2:start — starting SpO2 now")
        armed, pending_on = False, False
        result = await _run_capture(kiosk, "spo2", lambda: SpO2Session(leds=kiosk.leds).run(USB_OXI))
        if not result:
            await asyncio.sleep(CAPTURE_RETRY_SECS)
            armed = True


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

async def main():
    leds = LEDController()
    USB_OXI.start()
    kiosk = Kiosk(leds)

    led_task = asyncio.create_task(leds.run())
    leds.set_state(LEDState.WAIT_BP)

    print("\n" + "=" * 60)
    print(f"  O-Health Vitals Kiosk — {KIOSK_ID} (Radxa Dragon Q6A)")
    print("  [build] state-machine v1 + spo2-usb-hid (CMS50E) + q6a-spidev + ble-fifo (BP/temp share the adapter) + bp-retry-by-address")
    print("=" * 60)

    global LOCAL_SOCK
    try:
        import vitals_local_socket
        LOCAL_SOCK = vitals_local_socket.start(KIOSK_ID, print)
    except (Exception, SystemExit) as e:
        LOCAL_SOCK = None
        print(f"  [warn] Local socket not started ({type(e).__name__}: {e}) -- vitals still go to the backend")

    await drain_spool()
    await _clear_bluez_pending(BP_ALLOWED_MAC)
    await _clear_bluez_pending(TEMP_ALLOWED_MAC)
    await _trust_ble_device(BP_ALLOWED_MAC)
    await _trust_ble_device(TEMP_ALLOWED_MAC)
    await BLE.start_scan()

    tasks = [
        asyncio.create_task(BLE.keep_scanning()),
        asyncio.create_task(ble_sensor_worker(kiosk, "bp", BP_ALLOWED_MAC, BPSession)),
        asyncio.create_task(ble_sensor_worker(kiosk, "temp", TEMP_ALLOWED_MAC, TempSession)),
        asyncio.create_task(spo2_worker(kiosk)),
    ]
    try:
        await kiosk.run()
    except KeyboardInterrupt:
        print("\n  Shut Down")
    finally:
        for t in tasks:
            t.cancel()
        await BLE.stop_scan()
        USB_OXI.stop()
        leds.shutdown()
        led_task.cancel()
        try:
            await led_task
        except asyncio.CancelledError:
            pass
        print("  Goodbye.")
        _console_log_fh.close()
        _downloads_log_fh.close()

if __name__ == "__main__":
    asyncio.run(main())
