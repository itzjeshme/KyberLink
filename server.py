"""
KyberLink — PC Host Server (vJoy edition)
===============================================================

What this does
---------------
1. Serves the mobile web app (index.html) over HTTP (or HTTPS when cert.pem + key.pem exist).
2. Runs a WebSocket server receiving the phone's 60Hz JSON stream:
       { "Normalized_Steering": -1.0..1.0, "Throttle_State": bool,
         "Brake_State": bool, "Custom_Keys": {"<key name>": bool, ...},
         "Horn_State": bool, "Left_Indicator_State": bool,
         "Right_Indicator_State": bool, "Light_Flash_State": bool,
         "Light_State": bool, "Wiper_State": bool }
3. Feeds a vJoy virtual joystick, which Windows and KyberLink see as a
   real DirectInput controller:
       - Steering     -> vJoy X axis  (absolute position, no mouse involved)
       - Throttle     -> vJoy Y axis  (ramped 0..1)
       - Brake        -> vJoy Z axis  (ramped 0..1)
       - Custom_Keys  -> keyboard keys via pynput (unchanged)
4. Optional force feedback. When the phone is switched to FFB mode (settings),
   the effects the game sends to the vJoy device (constant, ramp, square, sine,
   triangle, sawtooth up/down, spring, damper, inertia, friction) are played in
   software and streamed back to the phone, which turns its on-screen wheel with
   the game's force (no auto-centring) and vibrates. Extra messages:
       phone -> PC:  { "type": "config", "ffb": true|false }
       PC -> phone:  { "type": "ffb", "f": -1..1,      signed steering force
                       "v": 0..1,                      how hard to shake the phone
                       "c": [[kind, centre, k+, k-, sat+, sat-, dead], ...],
                                                        spring/damper/friction/inertia
                       "t": [effect types], "n": count }
                     { "type": "ffb_status", "available": bool, "seen": bool, ... }

A safety watchdog centers the wheel, zeroes the pedals and releases all keys
if the phone disconnects or goes quiet.

Windows only. Requires the vJoy driver (https://github.com/jshafer817/vJoy,
the maintained 2.1.9.x fork) with device 1 enabled and axes X, Y, Z. For FFB
mode also tick "Enable Effects" (and the effects you want) under Force Feedback in
"Configure vJoy".
"""

import asyncio
import copy
import ctypes
import functools
import http.server
import json
import math
import os
import select
import shutil
import socket
import ssl
import struct
import sys
import threading
import time
import traceback
from ctypes import wintypes
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple

try:
    from pynput.keyboard import Controller as KeyboardController, Key
except ImportError:
    print("ERROR: pynput is not installed.")
    print("        Run:  pip install -r requirements.txt")
    sys.exit(1)

try:
    import websockets
except ImportError:
    print("ERROR: websockets is not installed.")
    print("        Run:  pip install -r requirements.txt")
    sys.exit(1)

keyboard = KeyboardController()

_SPECIAL_KEYS = {
    "space": Key.space, "shift": Key.shift, "ctrl": Key.ctrl, "alt": Key.alt,
    "enter": Key.enter, "tab": Key.tab, "esc": Key.esc, "escape": Key.esc,
    "up": Key.up, "down": Key.down, "left": Key.left, "right": Key.right,
    "backspace": Key.backspace, "delete": Key.delete, "capslock": Key.caps_lock,
    **{f"f{n}": getattr(Key, f"f{n}") for n in range(1, 13)},
}


def resolve_key(name: str):
    name = (name or "").strip().lower()
    if not name:
        return None
    if name in _SPECIAL_KEYS:
        return _SPECIAL_KEYS[name]
    return name[0]  # literal character


# =====================================================================
# CONFIGURATION — edit these to taste
# =====================================================================

HTTP_PORT = 8000
WS_PORT = 8765

VJOY_DEVICE_ID = 1          # the vJoy device you enabled in "Configure vJoy"
STEER_AXIS = "X"            # X, Y, Z, RX, RY, RZ
THROTTLE_AXIS = "RX"
BRAKE_AXIS = "Z"
CLUTCH_AXIS = "RY"

# Forza Mode — matches the vjoy.reg GameInput RacingWheel descriptor
# Throttle/Brake/Clutch are axis-inverted: 0=full, max=released
FORZA_MODE_DEFAULT = False       # True = start in Forza mode
FORZA_STEER_AXIS = "X"          # AxisIndex 0, Invert=0
FORZA_THROTTLE_AXIS = "Z"       # AxisIndex 2, Invert=1 → send 1-value
FORZA_BRAKE_AXIS = "RX"         # AxisIndex 3, Invert=1
FORZA_CLUTCH_AXIS = "RY"        # AxisIndex 4, Invert=1
FORZA_HANDBRAKE_AXIS = "RZ"     # AxisIndex 5, Invert=0

# Controller Mode — virtual Xbox 360 gamepad via ViGEmBus (ViGEmClient.dll or vgamepad fallback)
CONTROLLER_MODE_DEFAULT = False
VIGEM_CONNECT_RETRY_S = 5.0     # matches x360ce ConnectRetryMs = 5000

# RPM Lights telemetry (auto-detected simultaneously; Fanaleds-compatible formats)
RPM_HZ = 60                     # telemetry poll & WebSocket stream rate when enabled
RPM_UDP_HOST = "0.0.0.0"
RPM_FORZA_PORT = 5300           # Forza Horizon 4/5 & Motorsport Data Out (Dash)
RPM_F1_PORT = 20777             # Codemasters / EA F1 2019-2025 UDP
RPM_DIRT_PORT = 30500           # DiRT Rally 2.0 / Codemasters OutSim UDP
RPM_OUTGAUGE_PORTS = (4444, 30000)  # BeamNG.drive (4444) & LFS/Fanaleds (30000)
RPM_STALE_S = 1.0               # treat UDP source as idle after 1s without packets
RPM_SHIFT_RATIO = 0.95          # Fanaleds default shift threshold (95% of max RPM)

OUTPUT_HZ = 120             # how often vJoy is updated (phone sends at 60Hz)

# Steering shaping. The phone already applies your Max Steering Angle, so
# keep these gentle. Set STEER_SMOOTHING = 0 to disable smoothing.
STEER_SMOOTHING = 0.01      # seconds (time constant). Higher = smoother but laggier
STEER_DEADZONE = 0.0        # 0.0-0.1; fraction of travel around center that reads as 0
STEER_EXPO = 1.0            # 1.0 = linear, >1 = finer control near center

# The phone's pedals are on/off buttons, so they're ramped into a smooth
# analog axis. Rates are in "full pedal travel per second".
THROTTLE_RISE, THROTTLE_FALL = 4.0, 8.0
BRAKE_RISE, BRAKE_FALL = 6.0, 12.0
CLUTCH_RISE, CLUTCH_FALL = 4.0, 8.0
THROTTLE_MAX = 1.0
BRAKE_MAX = 1.0
CLUTCH_MAX = 1.0

WATCHDOG_TIMEOUT = 0.75     # seconds of silence before inputs are released
RECENTER_DURATION = 0.25    # seconds for the wheel to return from full lock after a disconnect/pause

START_ENGAGED = True        # False = start paused until you press the hotkey
PAUSE_HOTKEY_VK = 0x78      # F9
PAUSE_HOTKEY_NAME = "F9"

# Force feedback (only used while the phone is in FFB mode)
FFB_HZ = 60                 # how often the effect engine is sampled and sent to the phone
FFB_GAIN = 1.0              # master scale for everything sent to the phone (the phone has its own sliders too)
FFB_INVERT = False          # True = flip steering force direction if the wheel pushes away from center
FFB_CONDITION_GAIN = 1.0    # strength of spring/damper/friction/inertia on the phone's wheel; 1.0 = as the game asks, 0 mutes them
FFB_TEXTURE_GAIN = 4.0      # how strongly quick force changes (kerbs, bumps, slip) shake the phone
FFB_TEXTURE_FLOOR = 0.008   # ...ignoring changes smaller than this, so smooth driving stays quiet
FFB_LOAD_VIBRATION = 0.3    # how much the steady steering force itself shakes the phone (0 = none)
FFB_FORCE_RANGE = None      # None = auto-detect how vJoy scales constant/ramp forces. If FFB feels dead
                            # (or far too strong) set 255 or 10000; the console says which one it detected.
FFB_DEBUG = False           # True = print every FFB packet vJoy delivers (use this if nothing happens)


# =====================================================================
# vJoy interface (ctypes wrapper around vJoyInterface.dll)
# =====================================================================

AXIS_USAGE = {"X": 0x30, "Y": 0x31, "Z": 0x32, "RX": 0x33, "RY": 0x34, "RZ": 0x35}
VJD_STAT_OWN, VJD_STAT_FREE, VJD_STAT_BUSY, VJD_STAT_MISS = 0, 1, 2, 3


class VJoyError(RuntimeError):
    pass


class VJoy:
    def __init__(self, device_id: int):
        self.id = device_id
        self.dll = self._load_dll()
        d = self.dll
        d.vJoyEnabled.restype = wintypes.BOOL
        d.GetVJDStatus.argtypes = [wintypes.UINT]
        d.GetVJDStatus.restype = ctypes.c_int
        d.AcquireVJD.argtypes = [wintypes.UINT]
        d.AcquireVJD.restype = wintypes.BOOL
        d.RelinquishVJD.argtypes = [wintypes.UINT]
        d.RelinquishVJD.restype = None
        d.ResetVJD.argtypes = [wintypes.UINT]
        d.ResetVJD.restype = wintypes.BOOL
        d.GetVJDAxisExist.argtypes = [wintypes.UINT, wintypes.UINT]
        d.GetVJDAxisExist.restype = wintypes.BOOL
        d.GetVJDAxisMax.argtypes = [wintypes.UINT, wintypes.UINT, ctypes.POINTER(wintypes.LONG)]
        d.GetVJDAxisMax.restype = wintypes.BOOL
        d.SetAxis.argtypes = [wintypes.LONG, wintypes.UINT, wintypes.UINT]
        d.SetAxis.restype = wintypes.BOOL
        d.SetBtn.argtypes = [wintypes.BOOL, wintypes.UINT, ctypes.c_ubyte]
        d.SetBtn.restype = wintypes.BOOL
        self._get_cont_pov_num = getattr(d, "GetVJDContPovNumber", None)
        if self._get_cont_pov_num is not None:
            self._get_cont_pov_num.argtypes = [wintypes.UINT]
            self._get_cont_pov_num.restype = ctypes.c_int
        self._get_disc_pov_num = getattr(d, "GetVJDDiscPovNumber", None)
        if self._get_disc_pov_num is not None:
            self._get_disc_pov_num.argtypes = [wintypes.UINT]
            self._get_disc_pov_num.restype = ctypes.c_int
        self._set_cont_pov = getattr(d, "SetContPov", None)
        if self._set_cont_pov is not None:
            self._set_cont_pov.argtypes = [wintypes.DWORD, wintypes.UINT, ctypes.c_ubyte]
            self._set_cont_pov.restype = wintypes.BOOL
        self._set_disc_pov = getattr(d, "SetDiscPov", None)
        if self._set_disc_pov is not None:
            self._set_disc_pov.argtypes = [ctypes.c_int, wintypes.UINT, ctypes.c_ubyte]
            self._set_disc_pov.restype = wintypes.BOOL

        if not d.vJoyEnabled():
            raise VJoyError("vJoy driver is not installed or not enabled.")
        status = d.GetVJDStatus(self.id)
        if status == VJD_STAT_MISS:
            raise VJoyError(f"vJoy device {self.id} is not configured. Open 'Configure vJoy' and enable it.")
        if status == VJD_STAT_BUSY:
            raise VJoyError(f"vJoy device {self.id} is in use by another program (a feeder?). Close it and retry.")
        if status != VJD_STAT_OWN and not d.AcquireVJD(self.id):
            raise VJoyError(f"Could not acquire vJoy device {self.id}.")
        d.ResetVJD(self.id)

        self.max = {}
        self.pov_mode = {}
        self._last = {}
        self._btn_last = {}
        self._pov_last = {}

    @staticmethod
    def _load_dll():
        sub = "x64" if struct.calcsize("P") == 8 else "x86"
        candidates = []
        for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            base = os.environ.get(env)
            if base:
                candidates.append(Path(base) / "vJoy" / sub / "vJoyInterface.dll")
        candidates.append(Path(__file__).resolve().parent / "vJoyInterface.dll")
        for path in candidates:
            if path.exists():
                try:
                    return ctypes.WinDLL(str(path))
                except OSError:
                    continue
        try:
            return ctypes.WinDLL("vJoyInterface.dll")
        except OSError:
            raise VJoyError("vJoyInterface.dll not found. Install vJoy, or copy the DLL next to server.py.")

    def init_axis(self, name: str) -> None:
        usage = AXIS_USAGE[name]
        if not self.dll.GetVJDAxisExist(self.id, usage):
            raise VJoyError(f"vJoy device {self.id} has no {name} axis. Enable it in 'Configure vJoy'.")
        m = wintypes.LONG(0)
        self.dll.GetVJDAxisMax(self.id, usage, ctypes.byref(m))
        self.max[name] = m.value or 32767

    def set_axis(self, name: str, fraction: float) -> int:
        """fraction 0..1 -> full axis range. Skips redundant writes."""
        fraction = max(0.0, min(1.0, fraction))
        value = int(round(fraction * self.max[name]))
        if self._last.get(name) != value:
            self.dll.SetAxis(value, self.id, AXIS_USAGE[name])
            self._last[name] = value
        return value

    def set_btn(self, button_id: int, pressed: bool) -> None:
        """button_id: 1-based button number. Skips redundant writes."""
        val = bool(pressed)
        if self._btn_last.get(button_id) != val:
            self.dll.SetBtn(val, self.id, button_id)
            self._btn_last[button_id] = val

    def init_pov(self, pov_id: int = 1) -> str:
        """Detect continuous (preferred) or discrete POV switch support for 1-based pov_id."""
        cont_n = self._get_cont_pov_num(self.id) if self._get_cont_pov_num is not None else 0
        if cont_n >= pov_id and self._set_cont_pov is not None:
            self.pov_mode[pov_id] = "cont"
            self.set_pov(pov_id, -1)
            return "cont"
        disc_n = self._get_disc_pov_num(self.id) if self._get_disc_pov_num is not None else 0
        if disc_n >= pov_id and self._set_disc_pov is not None:
            self.pov_mode[pov_id] = "disc"
            self.set_pov(pov_id, -1)
            return "disc"
        raise VJoyError(
            f"vJoy device {self.id} has no POV hat switch {pov_id}. "
            "Enable a Continuous (recommended) or Discrete POV switch in 'Configure vJoy' for D-pad."
        )

    def set_pov(self, pov_id: int, cont_value: int) -> None:
        """Set 1-based POV hat switch from hundredths of a degree (0..35999) or -1 for neutral."""
        mode = self.pov_mode.get(pov_id)
        if not mode:
            return
        val = -1 if cont_value < 0 else int(cont_value) % 36000
        if mode == "cont":
            if self._pov_last.get(pov_id) != val:
                raw = 0xFFFFFFFF if val < 0 else val
                self._set_cont_pov(raw, self.id, pov_id)
                self._pov_last[pov_id] = val
        elif mode == "disc":
            if val < 0:
                disc = -1
            elif val <= 4500 or val >= 31500:
                disc = 0  # Up / North
            elif val < 13500:
                disc = 1  # Right / East
            elif val <= 22500:
                disc = 2  # Down / South
            else:
                disc = 3  # Left / West
            if self._pov_last.get(pov_id) != disc:
                self._set_disc_pov(disc, self.id, pov_id)
                self._pov_last[pov_id] = disc

    def close(self) -> None:
        try:
            self.dll.ResetVJD(self.id)
            self.dll.RelinquishVJD(self.id)
        except Exception:
            pass


vjoy: "VJoy | None" = None


# =====================================================================
# Virtual Xbox 360 Controller (ViGEmBus via ViGEmClient.dll / vgamepad)
# =====================================================================
# Matches x360ce v4's ViGEmClient P/Invoke surface and XUSB_REPORT layout:
#   wButtons (u2), bLeftTrigger (u1), bRightTrigger (u1),
#   sThumbLX/LY/RX/RY (i2), plus PVIGEM_X360_NOTIFICATION rumble callback.

VIGEM_ERROR_NONE = 0x20000000
VIGEM_ERROR_NAMES = {
    0x20000000: "NONE",
    0xE0000001: "BUS_NOT_FOUND (install ViGEmBus driver)",
    0xE0000002: "NO_FREE_SLOT (max virtual controllers reached)",
    0xE0000003: "INVALID_TARGET",
    0xE0000004: "REMOVAL_FAILED",
    0xE0000005: "ALREADY_CONNECTED",
    0xE0000006: "TARGET_UNINITIALIZED",
    0xE0000007: "TARGET_NOT_PLUGGED_IN",
    0xE0000008: "BUS_VERSION_MISMATCH (update ViGEmBus driver)",
    0xE0000009: "BUS_ACCESS_FAILED",
    0xE0000010: "CALLBACK_ALREADY_REGISTERED",
    0xE0000011: "CALLBACK_NOT_FOUND",
    0xE0000012: "BUS_ALREADY_CONNECTED",
}

XUSB_BUTTON_BITS = {
    "dpad_up": 0x0001, "up": 0x0001,
    "dpad_down": 0x0002, "down": 0x0002,
    "dpad_left": 0x0004, "left": 0x0004,
    "dpad_right": 0x0008, "right": 0x0008,
    "start": 0x0010, "menu": 0x0010,
    "back": 0x0020, "view": 0x0020,
    "ls": 0x0040, "l3": 0x0040, "left_thumb": 0x0040,
    "rs": 0x0080, "r3": 0x0080, "right_thumb": 0x0080,
    "lb": 0x0100, "left_shoulder": 0x0100,
    "rb": 0x0200, "right_shoulder": 0x0200,
    "guide": 0x0400, "xbox": 0x0400,
    "a": 0x1000,
    "b": 0x2000,
    "x": 0x4000,
    "y": 0x8000,
}

XUSB_BUTTON_CANONICAL = {
    "dpad_up": "DPAD_UP",
    "dpad_down": "DPAD_DOWN",
    "dpad_left": "DPAD_LEFT",
    "dpad_right": "DPAD_RIGHT",
    "start": "START",
    "back": "BACK",
    "ls": "LS",
    "rs": "RS",
    "lb": "LB",
    "rb": "RB",
    "guide": "GUIDE",
    "a": "A",
    "b": "B",
    "x": "X",
    "y": "Y",
}


class XUsbReport(ctypes.Structure):
    _fields_ = [
        ("wButtons", ctypes.c_uint16),
        ("bLeftTrigger", ctypes.c_uint8),
        ("bRightTrigger", ctypes.c_uint8),
        ("sThumbLX", ctypes.c_int16),
        ("sThumbLY", ctypes.c_int16),
        ("sThumbRX", ctypes.c_int16),
        ("sThumbRY", ctypes.c_int16),
    ]


class ViGEmError(RuntimeError):
    def __init__(self, message: str, code: "int | None" = None):
        super().__init__(message)
        self.code = code


def _vigem_error_msg(code: int) -> str:
    unsigned = code & 0xFFFFFFFF
    name = VIGEM_ERROR_NAMES.get(unsigned)
    return f"{name} (0x{unsigned:08X})" if name else f"0x{unsigned:08X}"


def _encode_axis_i16(v: float) -> int:
    v = max(-1.0, min(1.0, float(v)))
    return int(round(v * 32767.0)) if v >= 0.0 else int(round(v * 32768.0))


def _encode_trigger_u8(v: float) -> int:
    return int(round(max(0.0, min(1.0, float(v))) * 255.0))


def _buttons_to_mask(buttons: dict) -> int:
    mask = 0
    if not isinstance(buttons, dict):
        return 0
    for name, pressed in buttons.items():
        if not pressed:
            continue
        bit = XUSB_BUTTON_BITS.get(str(name).strip().lower())
        if bit:
            mask |= bit
    return mask


def _mask_to_names(mask: int) -> list[str]:
    names = []
    for key, label in XUSB_BUTTON_CANONICAL.items():
        if mask & XUSB_BUTTON_BITS[key]:
            names.append(label)
    return names


_VIGEM_NOTIF_CB = (
    ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_void_p)
    if hasattr(ctypes, "WINFUNCTYPE")
    else ctypes.CFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_void_p)
)


class VirtualXbox360:
    """Virtual Xbox 360 gamepad using ViGEmClient.dll (ctypes) with optional vgamepad fallback."""

    def __init__(self):
        self.backend = ""
        self.available = False
        self.reason = "not initialized"
        self.attached = False
        self._dll = None
        self._client = None
        self._target = None
        self._notif_cb = None
        self._vg_pad = None
        self._vg_mod = None
        self._last_report = None
        self._last_connect_attempt = 0.0
        self._rumble_lock = threading.Lock()
        self._large_motor = 0
        self._small_motor = 0
        self._led_number = 0
        self._probe()

    @staticmethod
    def _find_vigem_dll():
        sub = "x64" if struct.calcsize("P") == 8 else "x86"
        here = Path(__file__).resolve().parent
        candidates = [
            here / "ViGEmClient.dll",
            here / sub / "ViGEmClient.dll",
            here / "ViGEmClient" / sub / "ViGEmClient.dll",
        ]
        for env in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432"):
            base = os.environ.get(env)
            if base:
                bp = Path(base)
                candidates.extend([
                    bp / "Nefarius Software Solutions" / "ViGEmBus" / "ViGEmClient.dll",
                    bp / "Nefarius Software Solutions" / "ViGEmBus" / sub / "ViGEmClient.dll",
                    bp / "ViGEmClient" / sub / "ViGEmClient.dll",
                    bp / "ViGEmClient" / "ViGEmClient.dll",
                ])
        for path in candidates:
            if path.exists():
                try:
                    return ctypes.CDLL(str(path)), f"ViGEmClient.dll ({path.name})"
                except OSError:
                    continue
        try:
            return ctypes.CDLL("ViGEmClient.dll"), "ViGEmClient.dll"
        except OSError:
            return None, ""

    def _bind_dll(self, dll) -> None:
        u32 = ctypes.c_uint32
        vp = ctypes.c_void_p
        dll.vigem_alloc.argtypes = []
        dll.vigem_alloc.restype = vp
        dll.vigem_free.argtypes = [vp]
        dll.vigem_free.restype = None
        dll.vigem_connect.argtypes = [vp]
        dll.vigem_connect.restype = u32
        dll.vigem_disconnect.argtypes = [vp]
        dll.vigem_disconnect.restype = None
        dll.vigem_target_x360_alloc.argtypes = []
        dll.vigem_target_x360_alloc.restype = vp
        dll.vigem_target_free.argtypes = [vp]
        dll.vigem_target_free.restype = None
        dll.vigem_target_add.argtypes = [vp, vp]
        dll.vigem_target_add.restype = u32
        dll.vigem_target_remove.argtypes = [vp, vp]
        dll.vigem_target_remove.restype = u32
        dll.vigem_target_is_attached.argtypes = [vp]
        dll.vigem_target_is_attached.restype = ctypes.c_bool
        dll.vigem_target_x360_update.argtypes = [vp, vp, XUsbReport]
        dll.vigem_target_x360_update.restype = u32
        dll.vigem_target_x360_register_notification.argtypes = [vp, vp, _VIGEM_NOTIF_CB, vp]
        dll.vigem_target_x360_register_notification.restype = u32
        dll.vigem_target_x360_unregister_notification.argtypes = [vp]
        dll.vigem_target_x360_unregister_notification.restype = None

    def _probe(self) -> None:
        dll, label = self._find_vigem_dll()
        if dll is not None:
            try:
                self._bind_dll(dll)
                self._dll = dll
                self.backend = label
                # Quick bus connectivity check without plugging a virtual pad yet
                client = dll.vigem_alloc()
                if not client:
                    self.available = False
                    self.reason = "vigem_alloc() failed"
                    return
                try:
                    err = dll.vigem_connect(client) & 0xFFFFFFFF
                    if err == VIGEM_ERROR_NONE:
                        dll.vigem_disconnect(client)
                        self.available = True
                        self.reason = ""
                    else:
                        self.available = False
                        self.reason = _vigem_error_msg(err)
                finally:
                    dll.vigem_free(client)
                return
            except Exception as exc:
                self._dll = None
                self.reason = f"ViGEmClient.dll load error: {exc}"

        try:
            import vgamepad as vg  # type: ignore
            self._vg_mod = vg
            self.backend = "vgamepad"
            self.available = True
            self.reason = ""
            return
        except Exception as exc:
            if not self.reason or self.reason == "not initialized":
                self.reason = (
                    "ViGEmClient.dll not found (and optional vgamepad not installed). "
                    "Install ViGEmBus + place ViGEmClient.dll next to server.py, or pip install vgamepad."
                )
            else:
                self.reason = f"{self.reason}; vgamepad unavailable ({exc})"
            self.available = False

    def _on_rumble(self, _client, _target, large_motor: int, small_motor: int, led_number: int, _user_data) -> None:
        with self._rumble_lock:
            self._large_motor = int(large_motor) & 0xFF
            self._small_motor = int(small_motor) & 0xFF
            self._led_number = int(led_number) & 0xFF

    def get_rumble(self) -> tuple[int, int, int]:
        with self._rumble_lock:
            return self._large_motor, self._small_motor, self._led_number

    def _clear_rumble(self) -> None:
        with self._rumble_lock:
            self._large_motor = 0
            self._small_motor = 0

    def connect(self, force: bool = False) -> bool:
        if self.attached:
            return True
        now = time.monotonic()
        if not force and self._last_connect_attempt and (now - self._last_connect_attempt) < VIGEM_CONNECT_RETRY_S:
            return False
        self._last_connect_attempt = now

        if self._dll is not None:
            client = None
            target = None
            try:
                client = self._dll.vigem_alloc()
                if not client:
                    raise ViGEmError("vigem_alloc() returned NULL")
                err = self._dll.vigem_connect(client) & 0xFFFFFFFF
                if err != VIGEM_ERROR_NONE:
                    raise ViGEmError(_vigem_error_msg(err), err)
                target = self._dll.vigem_target_x360_alloc()
                if not target:
                    raise ViGEmError("vigem_target_x360_alloc() returned NULL")
                err = self._dll.vigem_target_add(client, target) & 0xFFFFFFFF
                if err != VIGEM_ERROR_NONE:
                    raise ViGEmError(_vigem_error_msg(err), err)
                self._client = client
                self._target = target
                self._notif_cb = _VIGEM_NOTIF_CB(self._on_rumble)
                reg_err = self._dll.vigem_target_x360_register_notification(
                    client, target, self._notif_cb, None
                ) & 0xFFFFFFFF
                if reg_err != VIGEM_ERROR_NONE:
                    print(f"\n[X360] WARNING: rumble notification refused: {_vigem_error_msg(reg_err)}")
                    self._notif_cb = None
                self.attached = True
                self.available = True
                self.reason = ""
                self._last_report = None
                self.reset()
                print(f"\n[X360] Virtual Xbox 360 controller connected ({self.backend})")
                return True
            except Exception as exc:
                self.reason = str(exc)
                self.available = False
                if target:
                    try:
                        self._dll.vigem_target_remove(client, target)
                    except Exception:
                        pass
                    try:
                        self._dll.vigem_target_free(target)
                    except Exception:
                        pass
                if client:
                    try:
                        self._dll.vigem_disconnect(client)
                    except Exception:
                        pass
                    try:
                        self._dll.vigem_free(client)
                    except Exception:
                        pass
                self._client = None
                self._target = None
                self._notif_cb = None
                print(f"\n[X360] Could not connect virtual controller: {self.reason}")
                return False

        if self._vg_mod is not None:
            try:
                pad = self._vg_mod.VX360Gamepad()
                def _vg_cb(client, target, large_motor, small_motor, led_number, user_data):
                    self._on_rumble(client, target, large_motor, small_motor, led_number, user_data)
                try:
                    pad.register_notification(callback_function=_vg_cb)
                    self._notif_cb = _vg_cb
                except Exception as exc:
                    print(f"\n[X360] WARNING: vgamepad rumble callback unavailable: {exc}")
                    self._notif_cb = None
                self._vg_pad = pad
                self.attached = True
                self.available = True
                self.reason = ""
                self._last_report = None
                self.reset()
                print(f"\n[X360] Virtual Xbox 360 controller connected ({self.backend})")
                return True
            except Exception as exc:
                self.reason = str(exc)
                self.available = False
                self._vg_pad = None
                print(f"\n[X360] Could not connect vgamepad controller: {self.reason}")
                return False

        return False

    def update(self, buttons_mask: int, lt: int, rt: int, lx: int, ly: int = 0, rx: int = 0, ry: int = 0) -> None:
        if not self.attached:
            return
        buttons_mask = int(buttons_mask) & 0xFFFF
        lt = max(0, min(255, int(lt)))
        rt = max(0, min(255, int(rt)))
        lx = max(-32768, min(32767, int(lx)))
        ly = max(-32768, min(32767, int(ly)))
        rx = max(-32768, min(32767, int(rx)))
        ry = max(-32768, min(32767, int(ry)))
        state_tuple = (buttons_mask, lt, rt, lx, ly, rx, ry)
        if state_tuple == self._last_report:
            return

        if self._dll is not None and self._client and self._target:
            report = XUsbReport(
                wButtons=buttons_mask,
                bLeftTrigger=lt,
                bRightTrigger=rt,
                sThumbLX=lx,
                sThumbLY=ly,
                sThumbRX=rx,
                sThumbRY=ry,
            )
            err = self._dll.vigem_target_x360_update(self._client, self._target, report) & 0xFFFFFFFF
            if err != VIGEM_ERROR_NONE:
                self.reason = _vigem_error_msg(err)
                print(f"\n[X360] Report refused: {self.reason}")
                self.disconnect()
                return
            self._last_report = state_tuple
            return

        if self._vg_pad is not None:
            pad = self._vg_pad
            pad.report.wButtons = buttons_mask
            pad.report.bLeftTrigger = lt
            pad.report.bRightTrigger = rt
            pad.report.sThumbLX = lx
            pad.report.sThumbLY = ly
            pad.report.sThumbRX = rx
            pad.report.sThumbRY = ry
            pad.update()
            self._last_report = state_tuple

    def reset(self) -> None:
        """Equivalent to x360ce SetToRest(): zero all axes, triggers, and buttons."""
        self._last_report = None
        if self.attached:
            self.update(0, 0, 0, 0, 0, 0, 0)
        self._clear_rumble()

    def disconnect(self) -> None:
        if not self.attached and self._client is None and self._vg_pad is None:
            return
        try:
            self.reset()
        except Exception:
            pass
        if self._dll is not None:
            if self._target and self._notif_cb is not None:
                try:
                    self._dll.vigem_target_x360_unregister_notification(self._target)
                except Exception:
                    pass
            if self._client and self._target:
                try:
                    self._dll.vigem_target_remove(self._client, self._target)
                except Exception:
                    pass
            if self._target:
                try:
                    self._dll.vigem_target_free(self._target)
                except Exception:
                    pass
            if self._client:
                try:
                    self._dll.vigem_disconnect(self._client)
                except Exception:
                    pass
                try:
                    self._dll.vigem_free(self._client)
                except Exception:
                    pass
            self._client = None
            self._target = None
            self._notif_cb = None
        if self._vg_pad is not None:
            try:
                self._vg_pad.reset()
                self._vg_pad.update()
            except Exception:
                pass
            self._vg_pad = None
            self._notif_cb = None
        was_attached = self.attached
        self.attached = False
        self._last_report = None
        self._clear_rumble()
        if was_attached:
            print("\n[X360] Virtual Xbox 360 controller disconnected")

    def close(self) -> None:
        self.disconnect()


xbox_pad: "VirtualXbox360 | None" = None
vjoy_reason = ""


# =====================================================================
# Force feedback (FFB): game -> vJoy -> this program -> phone
# =====================================================================
#
# A game that treats the vJoy device as a force-feedback wheel loads DirectInput
# effects into the driver (constant, ramp, square/sine/triangle/sawtooth, spring,
# damper, inertia, friction) and vJoyInterface.dll hands them to us as HID PID
# packets. FfbEngine plays those effects in software and boils them down to what a
# phone can use, FFB_HZ times a second:
#
#   force  signed torque the game applies to the wheel (constant, ramp, slow waves).
#          The phone turns its on-screen wheel with it, so in a corner the wheel is
#          pulled back towards centre instead of snapping to centre when you let go.
#   conds  the spring / damper / friction / inertia effects. They depend on how the
#          wheel moves, so the phone evaluates them itself (no network lag in them).
#   vib    how hard to shake the phone: fast periodic effects, the "texture" in the
#          force (kerbs, bumps, slip) and a little of the steady load.

# vJoy packet types (FFBPType in vJoy's public.h)
PT_EFFREP, PT_ENVREP, PT_CONDREP, PT_PRIDREP, PT_CONSTREP, PT_RAMPREP = 0x01, 0x02, 0x03, 0x04, 0x05, 0x06
PT_EFOPREP, PT_BLKFRREP, PT_CTRLREP, PT_GAINREP = 0x0A, 0x0B, 0x0C, 0x0D
PACKET_NAMES = {
    0x01: "Set Effect", 0x02: "Set Envelope", 0x03: "Set Condition", 0x04: "Set Periodic",
    0x05: "Set Constant Force", 0x06: "Set Ramp", 0x07: "Custom Force Data", 0x08: "Download Sample",
    0x0A: "Effect Operation", 0x0B: "Block Free", 0x0C: "Device Control", 0x0D: "Device Gain",
    0x0E: "Set Custom Force", 0x11: "Create New Effect", 0x12: "Block Load", 0x13: "Pool Report",
}

# effect types (FFBEType) — the same list as the checkboxes in "Configure vJoy"
ET_CONST, ET_RAMP, ET_SQR, ET_SINE, ET_TRNGL, ET_STUP, ET_STDN, ET_SPRNG, ET_DMPR, ET_INRT, ET_FRCTN = range(1, 12)
PERIODIC_EFFECTS = (ET_SQR, ET_SINE, ET_TRNGL, ET_STUP, ET_STDN)
CONDITION_EFFECTS = (ET_SPRNG, ET_DMPR, ET_INRT, ET_FRCTN)
COND_KIND = {ET_SPRNG: 1, ET_DMPR: 2, ET_FRCTN: 3, ET_INRT: 4}          # what the phone is told
EFFECT_NAMES = {
    ET_CONST: "Constant", ET_RAMP: "Ramp", ET_SQR: "Square", ET_SINE: "Sine", ET_TRNGL: "Triangle",
    ET_STUP: "Sawtooth Up", ET_STDN: "Sawtooth Down", ET_SPRNG: "Spring", ET_DMPR: "Damper",
    ET_INRT: "Inertia", ET_FRCTN: "Friction", 12: "Custom",
}
_MEAN_ABS = {ET_SQR: 1.0, ET_SINE: 2.0 / math.pi, ET_TRNGL: 0.5, ET_STUP: 0.5, ET_STDN: 0.5}
_TEXTURE_TAU = 0.06         # s: changes in the force faster than this count as road "texture"
_RANGE_BLEND_S = 1.0        # s: fade-in when we decide a parameter is in vJoy's raw range (see _Range)

# effect operations (FFBOP) and device controls (FFB_CTRL)
EFF_START, EFF_SOLO, EFF_STOP = 1, 2, 3
CTRL_ENACT, CTRL_DISACT, CTRL_STOPALL, CTRL_DEVRST, CTRL_DEVPAUSE, CTRL_DEVCONT = 1, 2, 3, 4, 5, 6


def _clamp(v: float, lo: float, hi: float) -> float:
    return lo if v < lo else hi if v > hi else v


def _to_i16(val) -> int:
    """Interprets raw word value as signed 16-bit 2's complement (-32768..32767).
    Matches vJoy SDK's TwosCompWord2Int helper for HID FFB data."""
    v = int(val) & 0xFFFF
    return v - 0x10000 if v & 0x8000 else v


def _wave(etype: int, p: float) -> float:
    """One cycle of a periodic effect's waveform, p = 0..1 -> -1..1."""
    if etype == ET_SINE:
        return math.sin(2.0 * math.pi * p)
    if etype == ET_SQR:
        return 1.0 if p < 0.5 else -1.0
    if etype == ET_TRNGL:
        return 1.0 - 4.0 * abs(((p + 0.25) % 1.0) - 0.5)
    if etype == ET_STUP:
        return 2.0 * p - 1.0
    return 1.0 - 2.0 * p            # sawtooth down


def _enveloped(fx: "_Fx", level: float, t: float, dur) -> float:
    """Apply the effect's attack/fade envelope to a (non-negative) magnitude."""
    env = fx.env
    if env is None:
        return level
    attack, fade, attack_ms, fade_ms = env
    if attack_ms > 0 and t < attack_ms:
        level = attack + (level - attack) * (t / attack_ms)
    if dur is not None and fade_ms > 0 and t > dur - fade_ms:
        level += (fade - level) * ((t - (dur - fade_ms)) / fade_ms)
    return max(0.0, level)


class _Fx:
    """One effect block: a single DirectInput effect the game has created."""
    __slots__ = ("etype", "duration", "const", "ramp", "periodic", "cond", "env",
                 "playing", "t0", "loops", "implicit", "updates", "last_update")

    def __init__(self):
        self.etype = 0
        self.duration = None                 # ms; None = runs until stopped
        self.const = 0.0                     # constant force, -1..1
        self.ramp = (0.0, 0.0)               # start, end force (-1..1)
        self.periodic = (0.0, 0.0, 100.0)    # magnitude 0..1, offset -1..1, period ms
        self.cond = None                     # (centre, +coef, -coef, +sat, -sat, deadband) for the steering axis
        self.env = None                      # (attack level, fade level, attack ms, fade ms)
        self.playing = False
        self.t0 = 0.0
        self.loops = None                    # None = repeat until stopped
        self.implicit = False                # first heard of through a parameter report (never saw it set up or started)
        self.updates = 0
        self.last_update = 0.0


class FfbSample(NamedTuple):
    force: float        # signed, -1..1; positive pushes the wheel towards +steering (right)
    vib: float          # 0..1, how hard to shake the phone
    conds: list         # [[kind, centre, k+, k-, sat+, sat-, deadband], ...]  kind: 1 spring 2 damper 3 friction 4 inertia
    types: list         # effect type codes that are playing (for the readout)


class FfbEngine:
    """Software model of the effects a game has loaded into the vJoy device.

    The handler methods are called from vJoy's FFB thread; sample() is called from the
    asyncio loop. Everything is guarded by one lock.
    """

    def __init__(self):
        self._lock = threading.Lock()
        self._fx = {}                  # effect block index -> _Fx
        self.gain = 1.0                # device gain (0..1)
        self.actuators = True          # "enable/disable actuators" from the game
        self._paused_at = None
        self.packets = 0
        self.seen = False              # True once the game has sent us any FFB packet
        self.log = None                # optional callable(str): one-line notes on what the game is doing
        self._t_last = 0.0
        self._lp = 0.0                 # low-passed force: the "steady" part
        self._tex = 0.0                # smoothed texture level
        self._idle = True

    # ---- packet handlers (vJoy's thread) ----------------------------------

    def _note(self) -> None:
        if not self.seen:
            self.seen = True
            if self.log:
                self.log("first FFB packet received from the game ✓")
        self.packets += 1

    def _block(self, ebi: int, implicit: bool = False) -> _Fx:
        self._note()
        fx = self._fx.get(ebi)
        if fx is None:
            fx = self._fx[ebi] = _Fx()
            fx.implicit = implicit
        return fx

    @staticmethod
    def _touch(fx: _Fx) -> None:
        fx.updates += 1
        fx.last_update = time.perf_counter()

    def effect_report(self, ebi: int, etype: int, duration_ms: int) -> None:
        with self._lock:
            fx = self._block(ebi)
            fx.implicit = False
            # DirectInput's INFINITE arrives as 0xFFFF (vJoy's field tops out at 0x7FFF)
            fx.duration = None if duration_ms >= 0x7FFF else float(duration_ms)
            if self.log and fx.etype != etype:
                span = "until stopped" if fx.duration is None else f"{duration_ms} ms"
                self.log(f"game loaded effect {ebi}: {EFFECT_NAMES.get(etype, etype)} ({span})")
            fx.etype = etype

    def envelope(self, ebi: int, attack_level: float, fade_level: float, attack_ms: float, fade_ms: float) -> None:
        with self._lock:
            self._block(ebi, implicit=True).env = (attack_level, fade_level, float(attack_ms), float(fade_ms))

    def constant(self, ebi: int, force: float) -> None:
        with self._lock:
            fx = self._block(ebi, implicit=True)
            self._touch(fx)
            fx.const = _clamp(force, -1.0, 1.0)
            fx.etype = fx.etype or ET_CONST
            if not fx.playing:
                fx.playing = True
                fx.t0 = time.perf_counter()
                fx.loops = None
                fx.duration = None
                if self.log:
                    self.log(f"effect {ebi} (Constant) active with force {fx.const:+.2f}")
            self.actuators = True
            self._paused_at = None

    def ramp(self, ebi: int, start: float, end: float) -> None:
        with self._lock:
            fx = self._block(ebi, implicit=True)
            self._touch(fx)
            fx.ramp = (_clamp(start, -1.0, 1.0), _clamp(end, -1.0, 1.0))
            fx.etype = fx.etype or ET_RAMP
            if not fx.playing:
                fx.playing = True
                fx.t0 = time.perf_counter()
            self.actuators = True
            self._paused_at = None

    def periodic(self, ebi: int, magnitude: float, offset: float, period_ms: float) -> None:
        with self._lock:
            fx = self._block(ebi, implicit=True)
            self._touch(fx)
            fx.periodic = (_clamp(magnitude, 0.0, 1.0), _clamp(offset, -1.0, 1.0), max(1.0, float(period_ms)))
            fx.etype = fx.etype or ET_SINE
            if not fx.playing:
                fx.playing = True
                fx.t0 = time.perf_counter()
            self.actuators = True
            self._paused_at = None

    def condition(self, ebi: int, is_y: bool, centre: float, pos_coef: float, neg_coef: float,
                  pos_sat: float, neg_sat: float, deadband: float) -> None:
        with self._lock:
            fx = self._block(ebi, implicit=True)
            self._touch(fx)
            if not is_y:               # only the X axis exists on a steering wheel
                fx.cond = (_clamp(centre, -1.0, 1.0), _clamp(pos_coef, -1.0, 1.0), _clamp(neg_coef, -1.0, 1.0),
                           _clamp(pos_sat, 0.0, 1.0), _clamp(neg_sat, 0.0, 1.0), abs(deadband))
            fx.etype = fx.etype or ET_SPRNG
            if not fx.playing:
                fx.playing = True
                fx.t0 = time.perf_counter()
                fx.loops = None
                fx.duration = None
                if self.log:
                    self.log(f"effect {ebi} (Condition) active: center {centre:+.2f}, coef +{pos_coef:.2f}/-{neg_coef:.2f}")
            self.actuators = True
            self._paused_at = None

    def effect_op(self, ebi: int, op: int, loops: int) -> None:
        now = time.perf_counter()
        with self._lock:
            self._note()
            if op == EFF_STOP:
                fx = self._fx.get(ebi)
                if fx:
                    fx.playing = False
                    fx.implicit = False
            elif op in (EFF_START, EFF_SOLO):
                if op == EFF_SOLO:
                    for other in self._fx.values():
                        other.playing = False
                fx = self._block(ebi)
                fx.implicit = False
                fx.playing = True
                fx.t0 = now
                fx.loops = None if loops >= 255 else max(1, loops)
                self.actuators = True
                self._paused_at = None

    def block_free(self, ebi: int) -> None:
        with self._lock:
            self._note()
            self._fx.pop(ebi, None)

    def device_control(self, ctrl: int) -> None:
        now = time.perf_counter()
        with self._lock:
            self._note()
            if ctrl == CTRL_STOPALL:
                for fx in self._fx.values():
                    fx.playing = False
                    fx.implicit = False
            elif ctrl == CTRL_DEVRST:
                self._fx.clear()
                self.actuators = True
                self._paused_at = None
            elif ctrl == CTRL_ENACT:
                self.actuators = True
            elif ctrl == CTRL_DISACT:
                self.actuators = False
            elif ctrl == CTRL_DEVPAUSE:
                if self._paused_at is None:
                    self._paused_at = now
            elif ctrl == CTRL_DEVCONT:
                if self._paused_at is not None:
                    shift = now - self._paused_at
                    for fx in self._fx.values():
                        fx.t0 += shift
                    self._paused_at = None

    def device_gain(self, gain_0_255: int) -> None:
        with self._lock:
            self._note()
            self.gain = _clamp(gain_0_255 / 255.0, 0.0, 1.0)

    # ---- sampling (asyncio thread) ----------------------------------------

    def sample(self, now: float, enabled_effects: dict = None, effect_intensities: dict = None) -> FfbSample:
        with self._lock:
            dt = _clamp(now - self._t_last, 0.001, 0.1)
            self._t_last = now

            if enabled_effects is None:
                enabled_effects = {}

            def is_vib_on(key):
                k_str = str(key)
                if k_str in enabled_effects:
                    return bool(enabled_effects[k_str])
                if key in enabled_effects:
                    return bool(enabled_effects[key])
                return True

            def effect_scale(key) -> float:
                if not is_vib_on(key):
                    return 0.0
                if not effect_intensities:
                    return 1.0
                k_str = str(key)
                raw = None
                if k_str in effect_intensities:
                    raw = effect_intensities[k_str]
                elif key in effect_intensities:
                    raw = effect_intensities[key]
                if raw is None:
                    return 1.0
                try:
                    val = float(raw)
                except (TypeError, ValueError):
                    return 1.0
                return _clamp(val, 0.0, 2.0) if math.isfinite(val) else 1.0

            # If an effect is receiving updates from the game, it is actively playing
            for fx in self._fx.values():
                if not fx.playing and (now - fx.last_update < 0.5) and fx.updates > 0:
                    fx.playing, fx.t0, fx.loops, fx.duration = True, now, None, None
                    if self.log:
                        self.log(f"effect ({EFFECT_NAMES.get(fx.etype, fx.etype)}) auto-started by active parameter stream")

            playing = [fx for fx in self._fx.values() if fx.playing]
            if not playing or not self.actuators or self._paused_at is not None:
                self._idle, self._tex = True, 0.0
                return FfbSample(0.0, 0.0, [], [])

            force = vib = 0.0
            conds, types = [], set()
            g = self.gain
            gc = g * FFB_CONDITION_GAIN
            for fx in playing:
                f, v, cond = self._contribution(fx, now)
                if not fx.playing:                        # a finite effect just ended
                    continue
                force += f

                et = fx.etype
                if abs(f) > 1e-4 or fx.const != 0.0 or fx.ramp != (0.0, 0.0):
                    if et in (ET_CONST, ET_RAMP):
                        types.add(et)
                    elif fx.ramp != (0.0, 0.0):
                        types.add(ET_RAMP)
                    else:
                        types.add(ET_CONST)

                if v > 1e-4:
                    pet = et if et in PERIODIC_EFFECTS else ET_SINE
                    types.add(pet)
                    vib += v * effect_scale(pet)

                if cond is not None:
                    kind, centre, kp, kn, sp, sn, dead = cond
                    conds.append([kind, centre, kp * gc, kn * gc,
                                  (sp if sp > 0 else 1.0) * gc, (sn if sn > 0 else 1.0) * gc, dead])
                    cet = et if et in CONDITION_EFFECTS else ET_DMPR
                    types.add(cet)
                    c_scale = effect_scale(cet)
                    if c_scale > 0.0:
                        c_strength = max(abs(kp), abs(kn))
                        if c_strength > 0.05:
                            vib += min(0.3, c_strength * 0.25) * c_scale

            if not types:                                 # everything that was playing has just ended
                self._idle, self._tex = True, 0.0
                return FfbSample(0.0, 0.0, [], [])
            force = _clamp(force, -1.0, 1.0) * g
            vib = min(1.0, vib) * g

            # Road feel: whatever the force does faster than ~3 Hz (kerbs, bumps, slip, collisions) is texture.
            if self._idle:
                self._lp, self._idle = force, False      # start from the current force so an onset isn't texture
            tex = max(0.0, abs(force - self._lp) - FFB_TEXTURE_FLOOR) * FFB_TEXTURE_GAIN
            self._lp += (force - self._lp) * (1.0 - math.exp(-dt / _TEXTURE_TAU))
            tex = min(1.0, tex)
            self._tex += (tex - self._tex) * (1.0 - math.exp(-dt / (0.02 if tex > self._tex else 0.08)))

            extra_vib = 0.0
            if is_vib_on("0"):
                extra_vib += self._tex * effect_scale("texture")

            load_vib = FFB_LOAD_VIBRATION * abs(self._lp)
            force_active = [t for t in types if t in (ET_CONST, ET_RAMP)]
            if force_active:
                load_scale = max(effect_scale(t) for t in force_active)
                extra_vib += load_vib * load_scale
            else:
                extra_vib += load_vib * effect_scale(ET_CONST)

            vib = min(1.0, vib + extra_vib)
            return FfbSample(force, vib, conds, sorted(types))

    @staticmethod
    def _contribution(fx: _Fx, now: float):
        """(signed force, vibration, condition-or-None) of one playing effect right now."""
        t = max(0.0, (now - fx.t0) * 1000.0)                   # ms since Start
        dur = fx.duration
        is_active = (now - fx.last_update) < 0.5
        if dur is not None and not is_active:
            if dur <= 0 or (fx.loops is not None and t >= dur * fx.loops):
                fx.playing = False
                return 0.0, 0.0, None
            t %= dur                                           # position inside the current loop

        force = 0.0
        vib = 0.0
        cond = None
        et = fx.etype

        # 1. Constant force (either standalone or along with condition/damper)
        if fx.const:
            c = fx.const
            force += math.copysign(_enveloped(fx, abs(c), t, dur), c)

        # 2. Ramp force
        if fx.ramp != (0.0, 0.0):
            a, b = fx.ramp
            v = a + (b - a) * (t / dur) if dur else a
            force += math.copysign(_enveloped(fx, abs(v), t, dur), v)

        # 3. Periodic effects
        if fx.periodic != (0.0, 0.0, 100.0):
            mag, off, period = fx.periodic
            mag = _enveloped(fx, mag, t, dur)
            pet = et if et in PERIODIC_EFFECTS else ET_SINE
            k = _clamp((1000.0 / period - 6.0) / 8.0, 0.0, 1.0)
            force += off + (1.0 - k) * mag * _wave(pet, (t / period) % 1.0)
            vib += k * mag * _MEAN_ABS.get(pet, 0.5)

        # 4. Condition effects (spring, damper, friction, inertia)
        if fx.cond is not None:
            cet = et if et in CONDITION_EFFECTS else ET_DMPR
            cond = [COND_KIND.get(cet, 2), *fx.cond]

        return force, vib, cond


ffb_engine = FfbEngine()


# ---- the vJoyInterface.dll side ------------------------------------------

def _struct(name: str, fields: list):
    """ctypes mirror of one of vJoy's FFB_* structs. The trailing slack means a DLL whose
    struct is a little bigger than ours can never write past the end of our buffer."""
    return type(name, (ctypes.Structure,), {"_fields_": fields + [("_slack", ctypes.c_ubyte * 48)]})


_U8, _U16, _I32, _U32 = ctypes.c_ubyte, ctypes.c_uint16, ctypes.c_int32, ctypes.c_uint32
_EffReport = _struct("_EffReport", [("ebi", _U8), ("etype", _I32), ("duration", _U16), ("trigger_rpt", _U16), ("sample_prd", _U16)])
_EffConst = _struct("_EffConst", [("ebi", _U8), ("magnitude", _I32)])
_EffRamp = _struct("_EffRamp", [("ebi", _U8), ("start", _I32), ("end", _I32)])
_EffPeriod = _struct("_EffPeriod", [("ebi", _U8), ("magnitude", _U32), ("offset", _I32), ("phase", _U32), ("period", _U32)])
_EffCond = _struct("_EffCond", [("ebi", _U8), ("is_y", _I32), ("centre", _I32), ("pos_coef", _I32), ("neg_coef", _I32),
                                ("pos_sat", _U32), ("neg_sat", _U32), ("deadband", _I32)])
_EffEnvlp = _struct("_EffEnvlp", [("ebi", _U8), ("attack_level", _U32), ("fade_level", _U32), ("attack_time", _U32), ("fade_time", _U32)])
_EffOp = _struct("_EffOp", [("ebi", _U8), ("op", _I32), ("loops", _U8)])


class _FfbData(ctypes.Structure):
    """vJoy's FFB_DATA: what the callback receives a pointer to."""
    _pack_ = 1
    _fields_ = [("size", ctypes.c_uint32), ("cmd", ctypes.c_uint32), ("data", ctypes.POINTER(ctypes.c_ubyte))]


_FFB_CALLBACK = ctypes.WINFUNCTYPE(None, ctypes.c_void_p, ctypes.c_void_p)


def _say(text: str) -> None:
    print(f"\n[FFB] {text}")


class _Range:
    """Turns one kind of vJoy parameter into -1..1 (signed) or 0..1 (unsigned).

    Depending on the game and vJoy build, values arrive in:
      * raw HID byte scale (±127 or ±255)
      * per-mille scale (±1000, e.g. 500 = 50% strength)
      * DirectInput scale (±10000)

    This automatically detects which scale the game is using:
      * peak > 1050 -> ±10000 scale
      * peak between raw_limit and 1050 -> ±1000 scale
      * peak <= raw_limit -> raw ±raw_full scale
    """

    def __init__(self, name: str, raw_limit: int, raw_full: float, min_peak: float, min_count: int,
                 override=None, verbose: bool = False):
        self.name, self.raw_limit, self.raw_full = name, raw_limit, float(raw_full)
        self.min_peak, self.min_count, self.verbose = min_peak, min_count, verbose
        self.override = float(override) if override else None     # the user knows best (FFB_FORCE_RANGE)
        self.peak, self.count = 0.0, 0
        self.mode = "scaled"                  # "scaled" = ±10000, "1000" = ±1000, "raw" = ±raw_full
        self._raw_since = 0.0
        self._said_mode = None

    def __call__(self, value: float) -> float:
        if self.override:                     # pinned: full scale is exactly what the user said
            return _clamp(value / self.override, -1.0, 1.0)
        a = abs(value)
        if a:
            self.count += 1
            if a > self.peak:
                self.peak = a
        self._decide()
        if self.mode == "raw":
            full = self.raw_full
        elif self.mode == "1000":
            full = 1000.0
        else:
            full = 10000.0
        return _clamp(value / full, -1.0, 1.0)

    def _decide(self) -> None:
        if self.peak > 1050:
            if self.mode != "scaled":
                self.mode = "scaled"
                _say(f"{self.name}: saw {self.peak:.0f} > 1000 - using the ±10000 scale")
            elif self._said_mode != "scaled":
                _say(f"{self.name}: values reach {self.peak:.0f} - using the documented ±10000 scale")
            self._said_mode = "scaled"
        elif self.count >= 5 and self.peak > self.raw_limit and self.peak <= 1050:
            if self.mode != "1000":
                self.mode = "1000"
                _say(f"{self.name}: {self.count} values peaking at {self.peak:.0f} - auto-detected ±1000 scale (e.g. 500 = 50%)")
            self._said_mode = "1000"
        elif self.count >= self.min_count and self.peak <= self.raw_limit and self.peak >= self.min_peak:
            if self.mode != "raw":
                self.mode = "raw"
                _say(f"{self.name}: {self.count} values peaking at {self.peak:.0f} - using raw ±{self.raw_full:.0f} scale")
            self._said_mode = "raw"

    def weak_hint(self) -> str:
        """Non-empty when the game is clearly sending something but it all rounds to nothing."""
        if not self.override and self.mode == "scaled" and self.count >= 400 and self.peak <= self.raw_limit:
            return (f"The game's {self.name} values are tiny (largest {self.peak:.0f}). If the wheel feels dead, "
                    f"set FFB_FORCE_RANGE = {self.raw_full:.0f} in server.py.")
        return ""


class VJoyFfb:
    """Registers a callback with vJoyInterface.dll and feeds the packets to an FfbEngine.

    The callback runs on a thread owned by the DLL, so it only parses and updates the
    engine's tables; the phone is told about the result from the asyncio loop.
    """

    def __init__(self, vjoy_dev: "VJoy", engine: FfbEngine):
        self.vjoy = vjoy_dev
        self.engine = engine
        self.ok = False
        self.reason = ""        # why FFB can't work (when ok is False)
        self.warning = ""       # a non-fatal warning (when ok is True)
        self._cb = None         # keep a reference or ctypes frees the callback
        self._warned = set()
        self._seen_types = set()
        self._logged_packets = 0
        self._const_logs = 0
        self._cond_logs = 0
        self.packet_counts = {}
        self._const_r = _Range("constant force", 256, 255, 64, 150, FFB_FORCE_RANGE, verbose=True)
        self._ramp_r = _Range("ramp", 128, 127, 32, 20, FFB_FORCE_RANGE)
        self._period_mag, self._period_off = _Range("periodic magnitude", 255, 255, 64, 20), _Range("periodic offset", 128, 127, 32, 20)
        self._cond_signed, self._cond_unsigned = _Range("condition coefficients", 128, 127, 32, 20, FFB_FORCE_RANGE), _Range("condition limits", 255, 255, 64, 20, FFB_FORCE_RANGE)
        self._env_r = _Range("envelope", 255, 255, 64, 10)
        engine.log = _say

    @property
    def hint(self) -> str:
        return " ".join(h for h in (self.warning, self._const_r.weak_hint()) if h)

    def _bind(self, struct_type, *names):
        for name in names:
            fn = getattr(self.vjoy.dll, name, None)
            if fn is not None:
                fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(struct_type)]
                fn.restype = ctypes.c_uint32                    # DWORD: 0 = ERROR_SUCCESS
                return fn
        return None

    def start(self) -> bool:
        d = self.vjoy.dll
        register = getattr(d, "FfbRegisterGenCB", None)
        self._type = self._bind(ctypes.c_int32, "Ffb_h_Type")
        self._report = self._bind(_EffReport, "Ffb_h_Eff_Report")
        self._const = self._bind(_EffConst, "Ffb_h_Eff_Constant", "Ffb_h_Eff_Const")
        self._op = self._bind(_EffOp, "Ffb_h_EffOp", "Ffb_h_Eff_Op")
        self._ramp = self._bind(_EffRamp, "Ffb_h_Eff_Ramp")
        self._period = self._bind(_EffPeriod, "Ffb_h_Eff_Period")
        self._cond = self._bind(_EffCond, "Ffb_h_Eff_Cond")
        self._envlp = self._bind(_EffEnvlp, "Ffb_h_Eff_Envlp")
        self._ebi = self._bind(ctypes.c_uint32, "Ffb_h_EffectBlockIndex", "Ffb_h_EBI")
        self._ctrl = self._bind(ctypes.c_int32, "Ffb_h_DevCtrl")
        self._gain = self._bind(ctypes.c_ubyte, "Ffb_h_DevGain")

        if register is None or None in (self._type, self._report, self._const, self._op):
            self.reason = "vJoyInterface.dll has no force-feedback functions (use vJoy 2.1.9.x from github.com/jshafer817/vJoy)"
            return False
        missing = [n for n, fn in (("ramp", self._ramp), ("periodic", self._period), ("condition", self._cond),
                                   ("envelope", self._envlp), ("block free", self._ebi), ("device control", self._ctrl),
                                   ("device gain", self._gain)) if fn is None]
        if missing:
            _say(f"note: this vJoyInterface.dll can't decode: {', '.join(missing)} packets (those are ignored)")

        is_ffb = getattr(d, "IsDeviceFfb", None)
        if is_ffb is not None:
            try:
                is_ffb.argtypes = [wintypes.UINT]
                is_ffb.restype = wintypes.BOOL
                if not is_ffb(self.vjoy.id):
                    self.warning = f"vJoy says device {self.vjoy.id} has force feedback off - tick 'Enable Effects' in Configure vJoy."
                    _say(f"warning: {self.warning}")
            except Exception:
                pass

        self._cb = _FFB_CALLBACK(self._on_packet)
        register.argtypes = [_FFB_CALLBACK, ctypes.c_void_p]
        register.restype = None
        register(self._cb, None)
        start = getattr(d, "FfbStart", None)                    # older vJoy builds want the queue started explicitly
        if start is not None:
            try:
                start.argtypes = [wintypes.UINT]
                start.restype = wintypes.BOOL
                start(self.vjoy.id)
            except Exception:
                pass
        self.ok = True
        return True

    # ---- callback (runs on vJoy's thread) ---------------------------------

    def _on_packet(self, pkt, _user) -> None:
        if not pkt:
            return
        try:
            self._dispatch(pkt)
        except Exception:
            if "dispatch" not in self._warned:                  # report once, never spam the console
                self._warned.add("dispatch")
                traceback.print_exc()

    @staticmethod
    def _call(fn, pkt, out) -> bool:
        return fn is not None and fn(pkt, ctypes.byref(out)) == 0

    @staticmethod
    def _log(text: str) -> None:
        if FFB_DEBUG:
            _say(text)

    def _dispatch(self, pkt) -> None:
        ptype = ctypes.c_int32(0)
        has_type = self._call(self._type, pkt, ptype)
        t = ptype.value if has_type else 0

        ebi_val = ctypes.c_uint32(0)
        has_ebi = self._ebi is not None and self._call(self._ebi, pkt, ebi_val)
        hdr_ebi = int(ebi_val.value & 0xFF) if has_ebi else 0

        pname = PACKET_NAMES.get(t, f"Type {t}")
        self.packet_counts[pname] = self.packet_counts.get(pname, 0) + 1

        if self._logged_packets < 15 or FFB_DEBUG:
            self._logged_packets += 1
            hdr = ctypes.cast(pkt, ctypes.POINTER(_FfbData)).contents
            n = max(0, min(int(hdr.size) - 8, 16))
            raw = bytes(hdr.data[:n]).hex(" ") if hdr.data and n else ""
            _say(f"Packet #{self.engine.packets + 1}: {pname} (ebi={hdr_ebi}) [{raw}]")
        elif pname not in self._seen_types:
            self._seen_types.add(pname)
            _say(f"New FFB packet type: {pname} (ebi={hdr_ebi})")

        eng = self.engine

        if t == PT_EFFREP or (not has_type and self._report):
            r = _EffReport()
            if self._call(self._report, pkt, r):
                e_id = hdr_ebi or r.ebi
                self._log(f"  effect {e_id}: type {r.etype}, duration {r.duration} ms")
                eng.effect_report(e_id, r.etype, r.duration)
                return

        if t == PT_CONSTREP or (not has_type and self._const):
            r = _EffConst()
            if self._call(self._const, pkt, r):
                e_id = hdr_ebi or r.ebi
                mag = _to_i16(r.magnitude)
                scaled = self._const_r(mag)
                if self._const_logs < 5:
                    self._const_logs += 1
                    _say(f"Constant force packet: ebi={e_id}, raw={r.magnitude}, signed={mag}, scaled={scaled:+.2f}")
                eng.constant(e_id, scaled)
                return

        if t == PT_EFOPREP or (not has_type and self._op):
            r = _EffOp()
            if self._call(self._op, pkt, r):
                e_id = hdr_ebi or r.ebi
                self._log(f"  effect {e_id}: operation {r.op}, loops {r.loops}")
                eng.effect_op(e_id, r.op, r.loops)
                return

        if t == PT_RAMPREP or (not has_type and self._ramp):
            r = _EffRamp()
            if self._call(self._ramp, pkt, r):
                e_id = hdr_ebi or r.ebi
                start = _to_i16(r.start)
                end = _to_i16(r.end)
                self._log(f"  effect {e_id}: ramp {start} -> {end}")
                eng.ramp(e_id, self._ramp_r(start), self._ramp_r(end))
                return

        if t == PT_PRIDREP or (not has_type and self._period):
            r = _EffPeriod()
            if self._call(self._period, pkt, r):
                e_id = hdr_ebi or r.ebi
                off = _to_i16(r.offset)
                self._log(f"  effect {e_id}: periodic magnitude {r.magnitude}, offset {off}, period {r.period} ms")
                eng.periodic(e_id, self._period_mag(r.magnitude), self._period_off(off), r.period)
                return

        if t == PT_CONDREP or (not has_type and self._cond):
            r = _EffCond()
            if self._call(self._cond, pkt, r):
                e_id = hdr_ebi or r.ebi
                centre = _to_i16(r.centre)
                pos_coef = _to_i16(r.pos_coef)
                neg_coef = _to_i16(r.neg_coef)
                s, u = self._cond_signed, self._cond_unsigned
                if self._cond_logs < 5:
                    self._cond_logs += 1
                    _say(f"Condition packet: ebi={e_id}, is_y={r.is_y}, centre={centre}, +coef={pos_coef}, -coef={neg_coef}")
                eng.condition(e_id, bool(r.is_y), s(centre), s(pos_coef), s(neg_coef),
                              u(r.pos_sat), u(r.neg_sat), u(r.deadband))
                return

        if t == PT_ENVREP:
            r = _EffEnvlp()
            if self._call(self._envlp, pkt, r):
                e_id = hdr_ebi or r.ebi
                self._log(f"  effect {e_id}: envelope attack {r.attack_level}/{r.attack_time} ms, fade {r.fade_level}/{r.fade_time} ms")
                u = self._env_r
                eng.envelope(e_id, u(r.attack_level), u(r.fade_level), r.attack_time, r.fade_time)
                return

        if t == PT_BLKFRREP:
            idx = ctypes.c_uint32(0)
            if self._call(self._ebi, pkt, idx):
                e_id = int(idx.value & 0xFF)
                self._log(f"  free effect {e_id}")
                eng.block_free(e_id)
                return

        if t == PT_CTRLREP:
            ctrl = ctypes.c_int32(0)
            if self._call(self._ctrl, pkt, ctrl):
                self._log(f"  device control {ctrl.value}")
                eng.device_control(ctrl.value)
                return

        if t == PT_GAINREP:
            g = ctypes.c_ubyte(0)
            if self._call(self._gain, pkt, g):
                self._log(f"  device gain {g.value}")
                eng.device_gain(g.value)
                return


ffb_bridge: "VJoyFfb | None" = None


# =====================================================================
# User-based settings database (settings.txt)
# =====================================================================

SETTINGS_FILE = Path(__file__).resolve().parent / "settings.txt"
SETTINGS_SCHEMA_VERSION = 2
VALID_GAME_MODES = ("normal", "forza", "controller")


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _default_pedal_curve(press: bool) -> dict:
    if press:
        return {
            "duration": 0.2,
            "keyframes": [
                {"t": 0.0, "val": 0.0, "handleIn": {"dt": -0.04, "dval": -20.0}, "handleOut": {"dt": 0.067, "dval": 33.333}},
                {"t": 0.2, "val": 100.0, "handleIn": {"dt": -0.067, "dval": -33.333}, "handleOut": {"dt": 0.04, "dval": 20.0}},
            ],
        }
    return {
        "duration": 0.2,
        "keyframes": [
            {"t": 0.0, "val": 100.0, "handleIn": {"dt": -0.04, "dval": 20.0}, "handleOut": {"dt": 0.067, "dval": -33.333}},
            {"t": 0.2, "val": 0.0, "handleIn": {"dt": -0.067, "dval": 33.333}, "handleOut": {"dt": 0.04, "dval": -20.0}},
        ],
    }


def _common_mode_defaults(rpm_lights: bool) -> dict:
    return {
        "maxAngle": 900,
        "steeringSensitivity": 1.0,
        "rpmLights": rpm_lights,
        "rpmPattern": "ltr",
        "rpmLedCount": 11,
        "rpmShiftFlash": True,
        "pedalRumbleEffects": {
            "lockup": True,
            "wheelspin": True,
            "shift": False,
            "revlimit": False,
            "crash": True,
            "gearchange": True,
            "offtrack": False,
            "kerbs": True,
            "road": False,
            "understeer": True,
        },
        "pedalRumbleIntensities": {
            "lockup": 1.0,
            "wheelspin": 0.8,
            "shift": 1.0,
            "revlimit": 0.4,
            "crash": 1.0,
            "gearchange": 1.0,
            "offtrack": 1.0,
            "kerbs": 1.0,
            "road": 1.0,
            "understeer": 1.0,
        },
        "flipUI": False,
        "menuBarPosition": "bottom",
        "layoutSnap": True,
        "layoutSnapStep": 2,
        "cockpitLayouts": {
            "touch": None,
            "gyro": None,
            "gyro-circle": None,
        },
        "gyroMode": False,
        "gyroExpo": 1.0,
        "gridLock": False,
        "throttleMode": "click",
        "brakeMode": "click",
        "clutchMode": "click",
        "clutchEnabled": True,
        "reversePedals": {
            "throttle": False,
            "brake": False,
            "clutch": False,
        },
        "slideToKers": False,
        "slideToShift": {
            "throttle": False,
            "brake": False,
            "clutch": False,
        },
        "pedalCurveSlideMode": {
            "throttle": False,
            "brake": False,
            "clutch": False,
        },
        "pedalCurves": {
            "throttle": {"press": _default_pedal_curve(True), "release": _default_pedal_curve(False)},
            "brake": {"press": _default_pedal_curve(True), "release": _default_pedal_curve(False)},
            "clutch": {"press": _default_pedal_curve(True), "release": _default_pedal_curve(False)},
        },
    }


def _ffb_mode_defaults() -> dict:
    return {
        "ffbMode": False,
        "ffbForce": 1.0,
        "ffbInvert": False,
        "ffbStrength": 1.0,
        "ffbEffects": {
            "1": True, "2": False, "3": True, "4": True, "5": True,
            "6": True, "7": True, "8": False, "9": False, "10": False,
            "11": True, "texture": True,
        },
        "ffbEffectIntensities": {
            "1": 0.3, "2": 1.0, "3": 1.2, "4": 0.8, "5": 0.7,
            "6": 0.7, "7": 0.7, "8": 1.0, "9": 1.0, "10": 1.0,
            "11": 0.3, "texture": 1.3,
        },
    }


def _normal_only_defaults() -> dict:
    return {
        "keyboardBindings": False,
        "customButtons": [
            {"label": "KERS", "key": "l"},
            {"label": "DRS", "key": "i"},
            {"label": "GEAR UP", "key": "e"},
            {"label": "LOOK BACK", "key": "k"},
            {"label": "HANDBRAKE", "key": "space"},
            {"label": "GEAR DOWN", "key": "q"},
        ],
        "normalAux": {
            "leftInd": "9",
            "rightInd": "0",
            "lightFlash": "6",
            "light": "7",
            "wiper": "8",
        },
    }


def _controller_only_defaults() -> dict:
    return {
        "controllerRumbleEnabled": True,
        "controllerRumbleStrength": 1.0,
        "controllerButtons": [
            {"label": "ACCEPT", "xboxBtn": "a"},
            {"label": "NITRO", "xboxBtn": "x"},
            {"label": "GEAR UP", "xboxBtn": "rb"},
            {"label": "CANCEL", "xboxBtn": "b"},
            {"label": "HANDBRAKE", "xboxBtn": "b"},
            {"label": "GEAR DOWN", "xboxBtn": "lb"},
        ],
        "controllerAux": {
            "horn": "xbox:ls",
            "leftInd": "xbox:dpad_left",
            "rightInd": "xbox:dpad_right",
            "light": "xbox:dpad_up",
            "wiper": "xbox:rs",
        },
    }


DEFAULT_MODE_SETTINGS: dict[str, dict] = {
    "normal": {**_common_mode_defaults(True), **_ffb_mode_defaults(), **_normal_only_defaults()},
    "forza": {**_common_mode_defaults(True), **_ffb_mode_defaults()},
    "controller": {**_common_mode_defaults(False), **_controller_only_defaults()},
}

ALL_KNOWN_MODE_KEYS: set[str] = set().union(*(d.keys() for d in DEFAULT_MODE_SETTINGS.values())) | {
    "forzaMode",
    "controllerMode",
}

DEFAULT_USER_SETTINGS: dict = {
    "activeMode": "normal",
    "modes": copy.deepcopy(DEFAULT_MODE_SETTINGS),
}


def normalize_mode_name(value) -> str:
    if isinstance(value, str):
        clean = value.strip().lower()
        if clean in VALID_GAME_MODES:
            return clean
    return "normal"


def _sanitize_mode_settings(mode: str, raw) -> dict:
    mode_key = normalize_mode_name(mode)
    defaults = DEFAULT_MODE_SETTINGS[mode_key]
    incoming = raw if isinstance(raw, dict) else {}
    filtered = {}
    for key, value in incoming.items():
        if key in defaults or key not in ALL_KNOWN_MODE_KEYS:
            filtered[key] = value
    return deep_merge(defaults, filtered)


def normalize_user_settings(stored_settings) -> dict:
    """Normalize v2 settings or migrate legacy v1 flat settings into schema v2."""
    if not isinstance(stored_settings, dict):
        return copy.deepcopy(DEFAULT_USER_SETTINGS)

    if isinstance(stored_settings.get("modes"), dict):
        active_mode = normalize_mode_name(stored_settings.get("activeMode"))
        raw_modes = stored_settings["modes"]
        modes = {m: _sanitize_mode_settings(m, raw_modes.get(m)) for m in VALID_GAME_MODES}
        extra_top = {
            k: copy.deepcopy(v)
            for k, v in stored_settings.items()
            if k not in ("activeMode", "modes") and k not in ALL_KNOWN_MODE_KEYS
        }
        return {**extra_top, "activeMode": active_mode, "modes": modes}

    # Legacy v1 flat profile: migrate only into its previously active mode;
    # the other two modes start fresh with their own defaults.
    if stored_settings.get("controllerMode"):
        prev_mode = "controller"
    elif stored_settings.get("forzaMode"):
        prev_mode = "forza"
    else:
        prev_mode = "normal"

    modes = {m: copy.deepcopy(DEFAULT_MODE_SETTINGS[m]) for m in VALID_GAME_MODES}
    modes[prev_mode] = _sanitize_mode_settings(prev_mode, stored_settings)
    return {
        "activeMode": prev_mode,
        "modes": modes,
    }


def deep_merge(base, override):
    """Recursively merge dicts so new defaults fill missing keys without losing existing or unknown keys."""
    if isinstance(base, dict) and isinstance(override, dict):
        merged = copy.deepcopy(base)
        for key, value in override.items():
            if key in merged and isinstance(merged[key], dict) and isinstance(value, dict):
                merged[key] = deep_merge(merged[key], value)
            else:
                merged[key] = copy.deepcopy(value)
        return merged
    return copy.deepcopy(override)


def normalize_username(username: str) -> tuple[str, str]:
    """Validate and normalize a username into (lookup_key, display_name)."""
    if not isinstance(username, str):
        raise ValueError("Username must be a string.")
    clean = " ".join(username.strip().split())
    if not clean:
        raise ValueError("Please enter a username.")
    if len(clean) > 32:
        raise ValueError("Username must be 32 characters or fewer.")
    if any(ord(ch) < 32 for ch in clean):
        raise ValueError("Username contains invalid control characters.")
    return clean.lower(), clean


class UserSettingsDB:
    """Thread-safe, forward-compatible JSON database backed by settings.txt."""

    def __init__(self, path: Path = SETTINGS_FILE):
        self.path = Path(path)
        self._lock = threading.Lock()
        self._data: dict = {"schema_version": SETTINGS_SCHEMA_VERSION, "users": {}}
        self._mtime_ns: int | None = None

    def ensure_file(self) -> None:
        with self._lock:
            self._load_locked(create_if_missing=True)

    def _fresh_db(self) -> dict:
        return {"schema_version": SETTINGS_SCHEMA_VERSION, "users": {}}

    def _migrate_locked(self, data: dict) -> tuple[dict, bool]:
        changed = False
        if not isinstance(data, dict):
            return self._fresh_db(), True
        if data.get("schema_version") != SETTINGS_SCHEMA_VERSION:
            data["schema_version"] = SETTINGS_SCHEMA_VERSION
            changed = True
        users = data.get("users")
        if not isinstance(users, dict):
            data["users"] = {}
            changed = True
        else:
            normalized_users = {}
            for raw_key, rec in users.items():
                if not isinstance(rec, dict):
                    changed = True
                    continue
                display = rec.get("username") or str(raw_key)
                try:
                    norm_key, norm_display = normalize_username(str(display))
                except ValueError:
                    changed = True
                    continue
                if norm_key != raw_key:
                    changed = True
                rec_copy = copy.deepcopy(rec)
                rec_copy["username"] = norm_display
                stored_settings = rec_copy.get("settings")
                if not isinstance(stored_settings, dict):
                    stored_settings = {}
                    changed = True
                merged_settings = normalize_user_settings(stored_settings)
                if merged_settings != stored_settings:
                    changed = True
                rec_copy["settings"] = merged_settings
                normalized_users[norm_key] = rec_copy
            data["users"] = normalized_users
        return data, changed

    def _load_locked(self, create_if_missing: bool = True) -> None:
        if not self.path.exists():
            self._data = self._fresh_db()
            self._mtime_ns = None
            if create_if_missing:
                self._save_locked()
            return

        stat = self.path.stat()
        if self._mtime_ns == stat.st_mtime_ns:
            return

        try:
            raw_text = self.path.read_text(encoding="utf-8")
            empty_file = not raw_text.strip()
            parsed = json.loads(raw_text) if not empty_file else self._fresh_db()
        except Exception as exc:
            backup = self.path.with_name(f"{self.path.name}.bak")
            try:
                shutil.copy2(self.path, backup)
                print(f"\n[DB] WARNING: {self.path.name} was invalid JSON ({exc}); backed up to {backup.name}")
            except Exception:
                print(f"\n[DB] WARNING: {self.path.name} was invalid JSON ({exc}); resetting.")
            self._data = self._fresh_db()
            self._save_locked()
            return

        migrated, changed = self._migrate_locked(parsed)
        self._data = migrated
        self._mtime_ns = stat.st_mtime_ns
        if changed or empty_file:
            self._save_locked()

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.path.with_name(f"{self.path.name}.tmp")
        content = json.dumps(self._data, indent=2, ensure_ascii=False) + "\n"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        for attempt in range(3):
            try:
                os.replace(tmp_path, self.path)
                break
            except PermissionError:
                if attempt == 2:
                    raise
                time.sleep(0.015)
        self._mtime_ns = self.path.stat().st_mtime_ns

    def list_usernames(self) -> list[str]:
        with self._lock:
            self._load_locked(create_if_missing=True)
            users = self._data.get("users", {})
            return sorted(
                (rec.get("username", key) for key, rec in users.items()),
                key=lambda name: name.lower(),
            )

    def login_user(self, username: str) -> dict:
        key, display_name = normalize_username(username)
        with self._lock:
            self._load_locked(create_if_missing=True)
            users = self._data.setdefault("users", {})
            existing = users.get(key)
            if existing is None:
                now_iso = _utc_now_iso()
                record = {
                    "username": display_name,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "settings": copy.deepcopy(DEFAULT_USER_SETTINGS),
                }
                users[key] = record
                self._save_locked()
                return {
                    "username": display_name,
                    "is_new": True,
                    "settings": copy.deepcopy(record["settings"]),
                }

            resolved = normalize_user_settings(existing.get("settings", {}))
            if resolved != existing.get("settings"):
                existing["settings"] = resolved
                existing["updated_at"] = _utc_now_iso()
                self._save_locked()
            return {
                "username": existing.get("username", display_name),
                "is_new": False,
                "settings": copy.deepcopy(resolved),
            }

    def save_user_settings(self, username: str, settings_patch: dict, replace: bool = False) -> dict:
        if not isinstance(settings_patch, dict):
            raise ValueError("Settings payload must be a JSON object.")
        key, display_name = normalize_username(username)
        with self._lock:
            self._load_locked(create_if_missing=True)
            users = self._data.setdefault("users", {})
            now_iso = _utc_now_iso()
            existing = users.get(key)
            if existing is None:
                merged = normalize_user_settings(settings_patch)
                users[key] = {
                    "username": display_name,
                    "created_at": now_iso,
                    "updated_at": now_iso,
                    "settings": merged,
                }
                canonical_name = display_name
            else:
                base = copy.deepcopy(DEFAULT_USER_SETTINGS) if replace else normalize_user_settings(existing.get("settings", {}))
                if isinstance(settings_patch.get("modes"), dict):
                    active_mode = normalize_mode_name(
                        settings_patch.get("activeMode", base.get("activeMode", "normal"))
                    )
                    raw_modes = settings_patch["modes"]
                    merged_modes = {}
                    for mode in VALID_GAME_MODES:
                        patch_mode = raw_modes.get(mode)
                        if isinstance(patch_mode, dict):
                            if replace:
                                merged_modes[mode] = _sanitize_mode_settings(mode, patch_mode)
                            else:
                                merged_modes[mode] = _sanitize_mode_settings(
                                    mode, deep_merge(base["modes"][mode], patch_mode)
                                )
                        else:
                            merged_modes[mode] = copy.deepcopy(base["modes"][mode])
                    extra_top = {
                        k: copy.deepcopy(v)
                        for k, v in base.items()
                        if k not in ("activeMode", "modes") and k not in ALL_KNOWN_MODE_KEYS
                    }
                    for k, v in settings_patch.items():
                        if k not in ("activeMode", "modes") and k not in ALL_KNOWN_MODE_KEYS:
                            extra_top[k] = copy.deepcopy(v)
                    merged = {**extra_top, "activeMode": active_mode, "modes": merged_modes}
                elif replace:
                    merged = normalize_user_settings(settings_patch)
                else:
                    target_mode = normalize_mode_name(base.get("activeMode", "normal"))
                    merged = copy.deepcopy(base)
                    merged["modes"][target_mode] = _sanitize_mode_settings(
                        target_mode, deep_merge(base["modes"][target_mode], settings_patch)
                    )
                existing["settings"] = merged
                existing["updated_at"] = now_iso
                canonical_name = existing.get("username", display_name)
            self._save_locked()
            return {"username": canonical_name, "settings": copy.deepcopy(merged)}

    def rename_user(self, old_username: str, new_username: str) -> dict:
        try:
            old_key, _ = normalize_username(old_username)
        except ValueError:
            raise ValueError("Source profile not found.")
        new_key, new_display = normalize_username(new_username)
        with self._lock:
            self._load_locked(create_if_missing=True)
            users = self._data.setdefault("users", {})
            existing = users.get(old_key)
            if existing is None:
                raise ValueError(f"Profile '{old_username}' was not found.")
            previous_display = existing.get("username", old_username)
            if new_key != old_key and new_key in users:
                conflict_name = users[new_key].get("username", new_display)
                raise ValueError(f"A profile named '{conflict_name}' already exists.")

            changed = (new_key != old_key) or (previous_display != new_display)
            if new_key != old_key:
                users.pop(old_key)
                users[new_key] = existing
            existing["username"] = new_display
            if changed:
                existing["updated_at"] = _utc_now_iso()
                self._save_locked()
            return {
                "old_username": previous_display,
                "username": new_display,
                "changed": changed,
            }


settings_db = UserSettingsDB()


# =====================================================================
# Shared controller state
# =====================================================================

class ControllerState:
    def __init__(self):
        self.steering = 0.0         # latest target from the phone (-1..1)
        self.throttle = 0.0           # latest requested pedal state (0..1)
        self.brake = 0.0            # latest requested pedal state (0..1)
        self.clutch = 0.0            # latest requested pedal state (0..1)
        self.custom_key_states = {}
        self.last_update = 0.0
        self.connected_addr = None
        self.injection_enabled = START_ENGAGED
        # what is currently written to vJoy (smoothed), for display
        self.out_steer = 0.0
        self.out_throttle = 0.0
        self.out_brake = 0.0
        self.out_clutch = 0.0
        # force feedback (see the FFB sections)
        self.ws = None                  # the connected phone's websocket
        self.ffb_enabled = False        # the phone is in FFB mode
        self.ffb_effects = {}           # effect_id -> bool (which effects vibrate)
        self.ffb_effect_intensities = {}  # effect_id -> float (0..2 intensity scale per effect)
        self.ffb_text = ""              # latest FFB numbers, for the console readout
        self.ffb_short = ""             # compact FFB readout for narrow terminals
        # Forza mode
        self.forza_mode = FORZA_MODE_DEFAULT
        self.handbrake = 0.0
        self.forza_buttons = {}   # button_id (1-based) -> bool
        self.normal_vjoy_buttons = {}  # button_id (1-based) -> bool (Normal mode when keyboard_bindings is False)
        self.keyboard_bindings = False  # Normal mode: False = vJoy buttons, True = pynput keyboard keys
        self.dpad = {"up": False, "down": False, "left": False, "right": False}
        # Controller mode (virtual Xbox 360 via ViGEm)
        self.controller_mode = CONTROLLER_MODE_DEFAULT and not FORZA_MODE_DEFAULT
        self.controller_rumble_enabled = True
        self.xbox_buttons = {}    # button name -> bool
        self.rumble_text = ""
        self.rumble_short = ""
        # RPM lights telemetry
        self.rpm_enabled = False
        self.pedal_rumble_enabled = False
        self.reverse_pedals = {"throttle": False, "brake": False, "clutch": False}
        self.rpm_text = ""
        self.pedal_direct = False
        # Active user profile
        self.current_user = None


controller = ControllerState()


def get_local_ip() -> str:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def shape_steering(v: float) -> float:
    v = max(-1.0, min(1.0, v))
    sign = 1.0 if v >= 0 else -1.0
    a = abs(v)
    if STEER_DEADZONE > 0:
        a = max(0.0, (a - STEER_DEADZONE) / (1.0 - STEER_DEADZONE))
    if STEER_EXPO != 1.0:
        a = a ** STEER_EXPO
    return sign * a


def _dpad_to_pov(dpad: dict) -> tuple[int, str]:
    """Convert dpad dict {up, down, left, right} to (continuous POV hundredths-deg or -1, short label)."""
    if not isinstance(dpad, dict):
        return -1, ""
    dx = (1 if dpad.get("right") else 0) - (1 if dpad.get("left") else 0)
    dy = (1 if dpad.get("up") else 0) - (1 if dpad.get("down") else 0)
    return {
        (0, 0): (-1, ""),
        (0, 1): (0, "U"),
        (1, 1): (4500, "UR"),
        (1, 0): (9000, "R"),
        (1, -1): (13500, "DR"),
        (0, -1): (18000, "D"),
        (-1, -1): (22500, "DL"),
        (-1, 0): (27000, "L"),
        (-1, 1): (31500, "UL"),
    }[(dx, dy)]


def approach(cur: float, target: float, rise: float, fall: float, dt: float) -> float:
    if target > cur:
        return min(target, cur + rise * dt)
    return max(target, cur - fall * dt)


# =====================================================================
# Output loop — the only place vJoy is written
# =====================================================================

async def output_loop():
    last = time.perf_counter()
    while True:
        await asyncio.sleep(1.0 / OUTPUT_HZ)
        now = time.perf_counter()
        dt = now - last
        last = now
        try:
            live = controller.injection_enabled and controller.connected_addr is not None

            # --- steering ---
            if live:
                target = shape_steering(controller.steering)
                if STEER_SMOOTHING > 0:
                    alpha = 1.0 - math.exp(-dt / STEER_SMOOTHING)
                    controller.out_steer += (target - controller.out_steer) * alpha
                else:
                    controller.out_steer = target
            else:
                rate = 1.0 / RECENTER_DURATION
                controller.out_steer = approach(controller.out_steer, 0.0, rate, rate, dt)

            # --- pedals ---
            thr_target = (THROTTLE_MAX * controller.throttle) if live else 0.0
            brk_target = (BRAKE_MAX * controller.brake) if live else 0.0
            clt_target = (CLUTCH_MAX * controller.clutch) if live else 0.0
            
            if controller.pedal_direct:
                controller.out_throttle = thr_target
                controller.out_brake = brk_target
                controller.out_clutch = clt_target
            else:
                controller.out_throttle = approach(controller.out_throttle, thr_target, THROTTLE_RISE, THROTTLE_FALL, dt)
                controller.out_brake = approach(controller.out_brake, brk_target, BRAKE_RISE, BRAKE_FALL, dt)
                controller.out_clutch = approach(controller.out_clutch, clt_target, CLUTCH_RISE, CLUTCH_FALL, dt)

            rev = controller.reverse_pedals
            thr_axis = (1.0 - controller.out_throttle) if rev.get("throttle") else controller.out_throttle
            brk_axis = (1.0 - controller.out_brake) if rev.get("brake") else controller.out_brake
            clt_axis = (1.0 - controller.out_clutch) if rev.get("clutch") else controller.out_clutch

            if controller.controller_mode:
                if xbox_pad is not None:
                    if not xbox_pad.attached:
                        xbox_pad.connect()
                    if xbox_pad.attached:
                        lx = _encode_axis_i16(controller.out_steer)
                        rt = _encode_trigger_u8(thr_axis)
                        lt = _encode_trigger_u8(brk_axis)
                        if live:
                            mask = _buttons_to_mask(controller.xbox_buttons)
                            for d_key in ("up", "down", "left", "right"):
                                if controller.dpad.get(d_key):
                                    mask |= XUSB_BUTTON_BITS[d_key]
                            clt_active = (controller.clutch == 0.0) if rev.get("clutch") else (controller.clutch > 0.0)
                            if clt_active:
                                mask |= XUSB_BUTTON_BITS["a"]
                        else:
                            mask = 0
                        xbox_pad.update(mask, lt, rt, lx, 0, 0, 0)
            elif vjoy is not None:
                if controller.forza_mode:
                    # Forza mode: steer normal, pedals inverted (0=full, max=released)
                    vjoy.set_axis(FORZA_STEER_AXIS, (controller.out_steer + 1.0) / 2.0)
                    vjoy.set_axis(FORZA_THROTTLE_AXIS, 1.0 - thr_axis)
                    vjoy.set_axis(FORZA_BRAKE_AXIS, 1.0 - brk_axis)
                    vjoy.set_axis(FORZA_CLUTCH_AXIS, 1.0 - clt_axis)
                    if FORZA_HANDBRAKE_AXIS in vjoy.max:
                        vjoy.set_axis(FORZA_HANDBRAKE_AXIS, controller.handbrake)
                    # Forza buttons (1-based)
                    for btn_id, pressed in controller.forza_buttons.items():
                        try:
                            vjoy.set_btn(btn_id, pressed)
                        except Exception:
                            pass
                    # Forza D-pad -> vJoy POV Switch 0 (1-based index 1)
                    pov_val, _ = _dpad_to_pov(controller.dpad) if live else (-1, "")
                    try:
                        vjoy.set_pov(1, pov_val)
                    except Exception:
                        pass
                else:
                    vjoy.set_axis(STEER_AXIS, (controller.out_steer + 1.0) / 2.0)
                    vjoy.set_axis(THROTTLE_AXIS, thr_axis)
                    vjoy.set_axis(BRAKE_AXIS, brk_axis)
                    vjoy.set_axis(CLUTCH_AXIS, clt_axis)
                    # Normal mode vJoy buttons (1-based) when Keyboard Bindings is OFF
                    if not controller.keyboard_bindings:
                        for btn_id, pressed in list(controller.normal_vjoy_buttons.items()):
                            try:
                                vjoy.set_btn(btn_id, pressed if live else False)
                            except Exception:
                                pass
                    # Normal D-pad -> vJoy POV Switch 0 (1-based index 1)
                    pov_val, _ = _dpad_to_pov(controller.dpad) if live else (-1, "")
                    try:
                        vjoy.set_pov(1, pov_val)
                    except Exception:
                        pass
        except Exception:
            traceback.print_exc()


# =====================================================================
# FFB streaming — effect engine -> phone
# =====================================================================

def ffb_status_message() -> str:
    ok = ffb_bridge is not None and ffb_bridge.ok
    return json.dumps({
        "type": "ffb_status",
        "available": ok,
        "reason": "" if ok else (ffb_bridge.reason if ffb_bridge else "force feedback was not started"),
        "hint": ffb_bridge.hint if ok else "",
        "seen": ffb_engine.seen,        # has the game sent any FFB packet yet?
    })


def _cond_for_phone(c: list) -> list:
    """[kind, centre, k+, k-, sat+, sat-, deadband] with the master gain applied to strengths and limits."""
    kind, centre, kpos, kneg, spos, sneg, dead = c
    g = FFB_GAIN
    return [kind, round(centre, 4), round(kpos * g, 4), round(kneg * g, 4), round(spos * g, 4), round(sneg * g, 4), round(dead, 4)]


def controller_status_message() -> str:
    ok = xbox_pad is not None and (xbox_pad.available or xbox_pad.attached)
    return json.dumps({
        "type": "controller_status",
        "available": ok,
        "attached": bool(xbox_pad and xbox_pad.attached),
        "backend": xbox_pad.backend if xbox_pad else "",
        "reason": "" if ok else (xbox_pad.reason if xbox_pad else "virtual Xbox 360 backend was not initialized"),
        "vjoy_available": vjoy is not None,
        "vjoy_reason": "" if vjoy is not None else vjoy_reason,
    })


async def ffb_loop():
    """While the phone is connected: stream DirectInput FFB (vJoy) or XInput rumble (Controller mode)."""
    period = 1.0 / FFB_HZ
    last_live = False
    last_status = None
    last_rumble_live = False
    last_ctrl_status = None
    while True:
        await asyncio.sleep(period)
        try:
            ws = controller.ws
            if ws is None:
                controller.ffb_text = ""
                controller.ffb_short = ""
                controller.rumble_text = ""
                controller.rumble_short = ""
                last_live, last_status = False, None
                last_rumble_live, last_ctrl_status = False, None
                continue

            ctrl_status = (
                id(ws),
                controller.controller_mode,
                bool(xbox_pad and xbox_pad.available),
                bool(xbox_pad and xbox_pad.attached),
                xbox_pad.reason if xbox_pad else "",
                vjoy is not None,
            )
            if ctrl_status != last_ctrl_status:
                last_ctrl_status = ctrl_status
                await ws.send(controller_status_message())

            if controller.controller_mode:
                controller.ffb_text = ""
                controller.ffb_short = ""
                last_live, last_status = False, None
                if xbox_pad is not None and xbox_pad.attached and controller.controller_rumble_enabled:
                    if controller.injection_enabled:
                        large_u8, small_u8, led_num = xbox_pad.get_rumble()
                    else:
                        large_u8, small_u8, led_num = 0, 0, 0
                    large = large_u8 / 255.0
                    small = small_u8 / 255.0
                    vib = min(1.0, max(large, small * 0.75))
                    if large > 0.002 or small > 0.002:
                        controller.rumble_text = f"  RMB L{large*100:3.0f}% S{small*100:3.0f}%"
                        controller.rumble_short = f" R{vib*100:2.0f}%"
                    else:
                        controller.rumble_text = ""
                        controller.rumble_short = ""
                    live_r = large > 0.002 or small > 0.002
                    if live_r or last_rumble_live:
                        msg = {
                            "type": "rumble",
                            "large": round(large, 4),
                            "small": round(small, 4),
                            "v": round(vib, 4),
                            "led": led_num,
                        }
                        await ws.send(json.dumps(msg, separators=(",", ":")))
                        last_rumble_live = live_r
                else:
                    controller.rumble_text = ""
                    controller.rumble_short = ""
                    if last_rumble_live:
                        await ws.send(json.dumps({"type": "rumble", "large": 0.0, "small": 0.0, "v": 0.0, "led": 0}, separators=(",", ":")))
                        last_rumble_live = False
                continue

            controller.rumble_text = ""
            controller.rumble_short = ""
            last_rumble_live = False

            s = ffb_engine.sample(time.perf_counter(), controller.ffb_effects, controller.ffb_effect_intensities)
            if not controller.ffb_enabled:
                controller.ffb_text = ""
                controller.ffb_short = ""
                last_live, last_status = False, None
                continue
            if not controller.injection_enabled:        # paused with the hotkey: the phone isn't driving
                s = FfbSample(0.0, 0.0, [], [])
            sign = -1.0 if FFB_INVERT else 1.0
            force = round(_clamp(s.force * FFB_GAIN * sign, -1.0, 1.0), 4)
            vib = round(min(1.0, s.vib * FFB_GAIN), 4)
            if vib < 0.002:                             # the phone ignores anything this faint; don't keep streaming for it
                vib = 0.0
            cond_str = ""
            if s.conds:
                d_max = max((max(abs(c[2]), abs(c[3])) for c in s.conds if c[0] == 2), default=0.0)
                s_max = max((max(abs(c[2]), abs(c[3])) for c in s.conds if c[0] == 1), default=0.0)
                if d_max > 0.001:
                    cond_str += f" D{d_max*100:2.0f}%"
                if s_max > 0.001:
                    cond_str += f" S{s_max*100:2.0f}%"

            if s.types:
                names = ",".join(EFFECT_NAMES.get(t, str(t)) for t in s.types)
            else:
                n_fx = len(ffb_engine._fx)
                names = f"idle({n_fx}fx)" if n_fx else "idle"
            controller.ffb_text = f"  FFB F{force:+.2f} V{vib*100:2.0f}%{cond_str} {names} [{ffb_engine.packets}pkts]"
            controller.ffb_short = f" FFB {force:+.2f} V{vib*100:2.0f}% [{ffb_engine.packets}p]"

            status = (id(ws), ffb_engine.seen, ffb_bridge.hint if ffb_bridge else "")
            if status != last_status:
                last_status = status
                await ws.send(ffb_status_message())
            live = abs(force) > 1e-4 or vib > 1e-4 or bool(s.conds)
            if live or last_live:                       # silent while idle; one final all-zero message tells the phone to stop
                msg = {"type": "ffb", "f": force, "v": vib, "n": len(s.types), "t": s.types,
                       "c": [_cond_for_phone(c) for c in s.conds]}
                await ws.send(json.dumps(msg, separators=(",", ":")))
                last_live = live
        except websockets.exceptions.ConnectionClosed:
            last_live, last_status = False, None
            last_rumble_live, last_ctrl_status = False, None
        except Exception:
            traceback.print_exc()


# =====================================================================
# RPM lights telemetry — Fanaleds-compatible shared memory & UDP parsers
# =====================================================================

_FILE_MAP_READ = 0x0004
_F1_HEADER_LAYOUTS = {
    # Verified from FanaLEDs.exe (FUN_00441f20..FUN_00444690):
    # format: (header_size, packet_id_off, player_idx_off, pkt6_stride, pkt7_stride)
    2019: (23, 5, 22, 66, 56),
    2020: (24, 5, 22, 58, 60),
    2021: (24, 5, 22, 60, 47),
    2022: (24, 5, 22, 60, 47),
    2023: (29, 6, 27, 60, 55),
    2024: (29, 6, 27, 60, 55),
    2025: (29, 6, 27, 60, 55),
}
_F1_MAX_CARS = 22
_OUTGAUGE_DL_SHIFT = 0x0001
_OUTGAUGE_DL_PITSPEED = 0x0008
_OUTGAUGE_DL_TC = 0x0010
_OUTGAUGE_DL_ABS = 0x0400


def _read_win_shm(name: str, size: int) -> bytes | None:
    """Read-only snapshot of an existing Windows named shared memory block (never creates one)."""
    if os.name != "nt":
        return None
    k32 = ctypes.windll.kernel32
    k32.OpenFileMappingW.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.LPCWSTR]
    k32.OpenFileMappingW.restype = wintypes.HANDLE
    k32.MapViewOfFile.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.DWORD, wintypes.DWORD, ctypes.c_size_t]
    k32.MapViewOfFile.restype = ctypes.c_void_p
    k32.UnmapViewOfFile.argtypes = [ctypes.c_void_p]
    k32.UnmapViewOfFile.restype = wintypes.BOOL
    k32.CloseHandle.argtypes = [wintypes.HANDLE]
    k32.CloseHandle.restype = wintypes.BOOL

    handle = k32.OpenFileMappingW(_FILE_MAP_READ, False, name)
    if not handle:
        return None
    view = None
    try:
        view = k32.MapViewOfFile(handle, _FILE_MAP_READ, 0, 0, size)
        if not view:
            return None
        return ctypes.string_at(view, size)
    except Exception:
        return None
    finally:
        if view:
            k32.UnmapViewOfFile(view)
        k32.CloseHandle(handle)


def _normalize_rpm_sample(
    source: str,
    rpm: float,
    max_rpm: float,
    gear: int = 0,
    max_gears: int = 0,
    pit: bool = False,
    active: bool = True,
    native_pct: bool = False,
    pct_override: float | None = None,
    shift_override: bool = False,
    speed: float = 0.0,
    throttle: float = 0.0,
    brake: float = 0.0,
    abs_active: bool = False,
    tc_active: bool = False,
    acc_g: tuple[float, float, float] | None = None,
    susp_travel: tuple[float, float, float, float] | None = None,
    front_slip: float = 0.0,
    tyres_out: int = 0,
) -> dict:
    if not active:
        return {
            "active": False, "rpm": 0, "max": 0, "pct": 0.0,
            "native": False, "shift": False, "pit": False, "gear": 0, "src": source,
            "lk": 0.0, "ws": 0.0, "spd": 0.0, "cr": 0.0, "to": 0, "kb": 0.0, "us": 0.0,
        }
    if not math.isfinite(rpm) or rpm < 0.0:
        rpm = 0.0
    if not math.isfinite(max_rpm) or max_rpm < 0.0:
        max_rpm = 0.0
    if not math.isfinite(speed) or speed < 0.0:
        speed = 0.0
    throttle = _clamp(throttle, 0.0, 1.0) if math.isfinite(throttle) else 0.0
    brake = _clamp(brake, 0.0, 1.0) if math.isfinite(brake) else 0.0
    if not math.isfinite(front_slip) or front_slip < 0.0:
        front_slip = 0.0
    tyres_out = max(0, min(4, int(tyres_out)))
    if pct_override is not None and math.isfinite(pct_override):
        pct = _clamp(pct_override, 0.0, 1.0)
    elif max_rpm > 1000.0:
        pct = _clamp(rpm / max_rpm, 0.0, 1.0)
    else:
        pct = 0.0
    top_gear = max_gears > 0 and gear >= max_gears
    shift = False
    if not top_gear:
        if shift_override:
            shift = True
        elif native_pct and pct >= RPM_SHIFT_RATIO:
            shift = True
        elif max_rpm > 1000.0 and rpm >= max_rpm * RPM_SHIFT_RATIO:
            shift = True
    return {
        "active": True,
        "rpm": int(round(rpm)),
        "max": int(round(max_rpm)),
        "pct": round(pct, 4),
        "native": bool(native_pct),
        "shift": bool(shift),
        "pit": bool(pit),
        "gear": int(gear),
        "src": source,
        "lk": 0.0,
        "ws": 0.0,
        "spd": 0.0,
        "cr": 0.0,
        "to": 0,
        "kb": 0.0,
        "us": 0.0,
        "_spd": speed,
        "_thr": throttle,
        "_brk": brake,
        "_abs": bool(abs_active),
        "_tc": bool(tc_active),
        "_acc_g": acc_g,
        "_susp": susp_travel,
        "_fslip": front_slip,
        "_tout": tyres_out,
    }


def read_ac_shared_memory() -> dict | None:
    """Read Assetto Corsa / ACC shared memory (acpmf_physics, acpmf_static, acpmf_graphics)."""
    phys = _read_win_shm("acpmf_physics", 252)
    static = _read_win_shm("acpmf_static", 0x1A0)
    gfx = _read_win_shm("acpmf_graphics", 8)
    if phys is None or static is None or gfx is None:
        return None
    status = struct.unpack_from("<i", gfx, 4)[0]
    if status in (0, 3):  # AC_OFF or AC_PAUSE (matches FUN_0043fa20)
        return _normalize_rpm_sample("AC / ACC", 0.0, 0.0, active=False)
    throttle = struct.unpack_from("<f", phys, 0x04)[0]
    brake = struct.unpack_from("<f", phys, 0x08)[0]
    ac_gear = struct.unpack_from("<i", phys, 0x10)[0]
    rpm = float(struct.unpack_from("<i", phys, 0x14)[0])
    speed_kmh = struct.unpack_from("<f", phys, 0x1C)[0]
    vx, vy, vz = struct.unpack_from("<fff", phys, 0x20)
    if math.isfinite(speed_kmh) and speed_kmh >= 0.0:
        speed = speed_kmh / 3.6
    elif all(math.isfinite(c) for c in (vx, vy, vz)):
        speed = math.sqrt(vx * vx + vy * vy + vz * vz)
    else:
        speed = 0.0
    acc_g = struct.unpack_from("<fff", phys, 0x2C)
    if not all(math.isfinite(c) for c in acc_g):
        acc_g = None
    wheel_slip = struct.unpack_from("<ffff", phys, 0x38)
    front_slip = max(abs(wheel_slip[0]), abs(wheel_slip[1])) if all(math.isfinite(c) for c in wheel_slip[:2]) else 0.0
    susp_travel = struct.unpack_from("<ffff", phys, 0xB8)
    if not all(math.isfinite(c) for c in susp_travel):
        susp_travel = None
    tyres_out = max(0, min(4, struct.unpack_from("<i", phys, 0xF4)[0]))
    pit = struct.unpack_from("<i", phys, 0xF8)[0] > 0
    max_rpm = float(struct.unpack_from("<i", static, 0x19C)[0])
    # AC gear: 0=R, 1=N, 2=1st... -> normalize to -1=R, 0=N, 1=1st...
    gear = ac_gear - 1
    return _normalize_rpm_sample(
        "AC / ACC", rpm, max_rpm, gear=gear, pit=pit, active=True,
        speed=speed, throttle=throttle, brake=brake,
        acc_g=acc_g, susp_travel=susp_travel, front_slip=front_slip, tyres_out=tyres_out,
    )


def parse_forza_packet(data: bytes) -> dict | None:
    """Parse Forza Horizon 4/5 (324B) & Forza Motorsport 7/2023 (311B/331B) UDP Dash packets."""
    n = len(data)
    if n not in (311, 324, 331) and n < 232:
        return None
    is_race_on = struct.unpack_from("<i", data, 0)[0]
    max_rpm = struct.unpack_from("<f", data, 8)[0]
    rpm = struct.unpack_from("<f", data, 16)[0]
    if not (math.isfinite(max_rpm) and math.isfinite(rpm)):
        return None
    if max_rpm < 0.0 or max_rpm > 30000.0 or rpm < 0.0 or rpm > 30000.0:
        return None
    source = "Forza Horizon" if n == 324 else "Forza Motorsport"
    if is_race_on == 0:
        return _normalize_rpm_sample(source, 0.0, 0.0, active=False)
    gear = 0
    speed = 0.0
    throttle = 0.0
    brake = 0.0
    dash_off = 0xF4 if n == 324 else (0xE8 if n in (311, 331) else None)
    if dash_off is not None and n >= dash_off + 0x4C:
        speed = struct.unpack_from("<f", data, dash_off + 0x0C)[0]
        throttle = data[dash_off + 0x47] / 255.0
        brake = data[dash_off + 0x48] / 255.0
        raw_gear = data[dash_off + 0x4B]
        gear = -1 if raw_gear == 0 else (0 if raw_gear == 11 else int(raw_gear))
    return _normalize_rpm_sample(
        source, rpm, max_rpm, gear=gear, active=True,
        speed=speed, throttle=throttle, brake=brake,
    )


def parse_outgauge_packet(data: bytes, peak_state: dict) -> dict | None:
    """Parse LFS / BeamNG.drive OutGauge UDP packets (92 or 96 bytes)."""
    if len(data) not in (92, 96):
        return None
    car = data[4:8].split(b"\x00", 1)[0].decode("ascii", errors="ignore").strip()
    raw_gear = data[10]
    speed = struct.unpack_from("<f", data, 12)[0]
    rpm = struct.unpack_from("<f", data, 16)[0]
    show_lights = struct.unpack_from("<I", data, 44)[0]
    throttle = struct.unpack_from("<f", data, 48)[0]
    brake = struct.unpack_from("<f", data, 52)[0]
    if not math.isfinite(rpm) or rpm < 0.0 or rpm > 30000.0:
        return None
    if peak_state.get("car") != car:
        peak_state["car"] = car
        peak_state["max_rpm"] = 7000.0
    if rpm > peak_state["max_rpm"]:
        peak_state["max_rpm"] = rpm * 1.02
    gear = raw_gear - 1  # OutGauge: 0=R, 1=N, 2=1st...
    shift_flag = bool(show_lights & _OUTGAUGE_DL_SHIFT)
    pit_flag = bool(show_lights & _OUTGAUGE_DL_PITSPEED)
    abs_flag = bool(show_lights & _OUTGAUGE_DL_ABS)
    tc_flag = bool(show_lights & _OUTGAUGE_DL_TC)
    return _normalize_rpm_sample(
        "OutGauge", rpm, peak_state["max_rpm"],
        gear=gear, pit=pit_flag, active=True, shift_override=shift_flag,
        speed=speed, throttle=throttle, brake=brake,
        abs_active=abs_flag, tc_active=tc_flag,
    )


def parse_dirt_packet(data: bytes) -> dict | None:
    """Parse Codemasters DiRT Rally 2.0 / GRID OutSim UDP packets (FUN_00441720)."""
    n = len(data)
    if n < 152:
        return None
    if struct.unpack_from("<H", data, 0)[0] in _F1_HEADER_LAYOUTS:
        return None
    speed = struct.unpack_from("<f", data, 0x1C)[0]
    throttle = struct.unpack_from("<f", data, 0x74)[0]
    brake = struct.unpack_from("<f", data, 0x7C)[0]
    raw_gear = struct.unpack_from("<f", data, 0x84)[0]
    raw_rpm = struct.unpack_from("<f", data, 0x94)[0]
    if not (math.isfinite(raw_gear) and math.isfinite(raw_rpm)):
        return None
    scale = 1.0 if n in (0x118, 0x509) else 10.0
    rpm = raw_rpm * scale
    max_rpm = 0.0
    if n >= 0x100:
        raw_max = struct.unpack_from("<f", data, 0xFC)[0]
        if math.isfinite(raw_max):
            max_rpm = raw_max * scale
    if rpm < 0.0 or rpm > 30000.0 or max_rpm < 0.0 or max_rpm > 30000.0:
        return None
    g_int = int(round(raw_gear))
    if n == 0x118:
        gear = g_int - 1
    else:
        gear = -1 if g_int == 10 else g_int
    return _normalize_rpm_sample(
        "DiRT / OutSim", rpm, max_rpm, gear=gear, active=True,
        speed=speed, throttle=throttle, brake=brake,
    )


def parse_f1_packet(data: bytes, f1_state: dict) -> dict | None:
    """Parse Codemasters / EA F1 2019-2025 UDP Packet 6 (CarTelemetry) and Packet 7 (CarStatus)."""
    if len(data) < 23:
        return None
    pkt_fmt = struct.unpack_from("<H", data, 0)[0]
    layout = _F1_HEADER_LAYOUTS.get(pkt_fmt)
    if layout is None:
        return None
    hdr_size, pid_off, idx_off, p6_stride, p7_stride = layout
    if len(data) < hdr_size:
        return None
    pkt_id = data[pid_off]
    player_idx = data[idx_off]
    if player_idx >= _F1_MAX_CARS:
        return None
    if f1_state.get("format") != pkt_fmt:
        f1_state["format"] = pkt_fmt
        f1_state["max_rpm"] = 0.0
        f1_state["max_gears"] = 0
        f1_state["pit"] = False
    if pkt_id == 7:
        base = hdr_size + player_idx * p7_stride
        if len(data) < base + 22:
            return None
        f1_state["pit"] = data[base + 4] == 1
        f1_state["max_rpm"] = float(struct.unpack_from("<H", data, base + 17)[0])
        f1_state["max_gears"] = int(data[base + 21])
        return None
    if pkt_id == 6:
        base = hdr_size + player_idx * p6_stride
        if len(data) < base + 20:
            return None
        speed = float(struct.unpack_from("<H", data, base + 0)[0]) / 3.6
        throttle = struct.unpack_from("<f", data, base + 2)[0]
        brake = struct.unpack_from("<f", data, base + 10)[0]
        gear = struct.unpack_from("<b", data, base + 15)[0]
        rpm = float(struct.unpack_from("<H", data, base + 16)[0])
        rev_pct = float(data[base + 19])
        pct = _clamp(rev_pct / 100.0, 0.0, 1.0)
        return _normalize_rpm_sample(
            f"F1 {pkt_fmt}",
            rpm,
            f1_state.get("max_rpm", 0.0),
            gear=gear,
            max_gears=f1_state.get("max_gears", 0),
            pit=bool(f1_state.get("pit", False)),
            active=True,
            native_pct=True,
            pct_override=pct,
            speed=speed,
            throttle=throttle,
            brake=brake,
        )
    return None


class RpmTelemetryEngine:
    """Simultaneously polls AC/ACC shared memory and listens on standard sim-racing UDP ports."""

    def __init__(self):
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread = None
        self._sockets: dict[socket.socket, str] = {}
        self.bound_ports: list[int] = []
        self.skipped_ports: list[str] = []
        self._last_udp_sample: dict | None = None
        self._last_udp_time: float = 0.0
        self._outgauge_peak: dict = {}
        self._f1_state: dict = {}
        self._ratio_hist: dict[int, list[float]] = {}
        self._ratio_src: str = ""
        self._prev_acc_g: tuple[float, float, float] | None = None
        self._prev_susp: tuple[float, float, float, float] | None = None

    @staticmethod
    def telemetry_active() -> bool:
        return bool(controller.rpm_enabled or controller.pedal_rumble_enabled or controller.ffb_enabled)

    def reset_pedal_history(self) -> None:
        self._ratio_hist.clear()
        self._ratio_src = ""
        self._prev_acc_g = None
        self._prev_susp = None

    def _finalize_sample(self, sample: dict) -> dict:
        if not sample.get("active"):
            self.reset_pedal_history()
            return sample
        src = sample.get("src", "")
        if src != self._ratio_src:
            self._ratio_hist.clear()
            self._ratio_src = src
            self._prev_acc_g = None
            self._prev_susp = None
        spd = float(sample.pop("_spd", 0.0))
        thr = float(sample.pop("_thr", 0.0))
        brk = float(sample.pop("_brk", 0.0))
        abs_on = bool(sample.pop("_abs", False))
        tc_on = bool(sample.pop("_tc", False))
        acc_g = sample.pop("_acc_g", None)
        susp = sample.pop("_susp", None)
        fslip = float(sample.pop("_fslip", 0.0))
        tyres_out = max(0, min(4, int(sample.pop("_tout", 0))))
        spd_kmh = max(0.0, spd * 3.6) if math.isfinite(spd) else 0.0
        gear = int(sample.get("gear", 0))
        rpm = float(sample.get("rpm", 0.0))
        hist = self._ratio_hist.setdefault(gear, [])
        if gear >= 1 and spd > 6.0 and rpm > 1200.0 and brk < 0.05:
            ratio = rpm / spd
            if len(hist) < 12 or ratio <= (sum(hist) / len(hist)) * 1.25:
                hist.append(ratio)
                if len(hist) > 50:
                    del hist[0]
        lockup = 0.0
        wheelspin = 0.0
        if brk > 0.1:
            if abs_on:
                lockup = 1.0
            elif thr < 0.1 and gear >= 1 and spd > 5.0 and len(hist) >= 12:
                base = sum(hist) / len(hist)
                if base > 0.0 and (rpm / spd) < base * 0.90:
                    lockup = _clamp((0.90 - (rpm / spd) / base) / 0.25, 0.35, 1.0)
        if thr > 0.15:
            if tc_on:
                wheelspin = 1.0
            elif gear >= 1 and spd > 5.0 and len(hist) >= 12:
                base = sum(hist) / len(hist)
                if base > 0.0 and (rpm / spd) > base * 1.12:
                    wheelspin = _clamp(((rpm / spd) / base - 1.12) / 0.30, 0.30, 1.0)

        crash = 0.0
        if acc_g is not None:
            gx, gy, gz = acc_g
            g_mag = math.sqrt(gx * gx + gy * gy + gz * gz)
            g_delta = 0.0
            if self._prev_acc_g is not None:
                px, py, pz = self._prev_acc_g
                g_delta = math.sqrt((gx - px) ** 2 + (gy - py) ** 2 + (gz - pz) ** 2)
            self._prev_acc_g = acc_g
            if spd_kmh >= 5.0 and (g_delta >= 3.5 or g_mag >= 8.5):
                crash = _clamp(max((g_delta - 3.5) / 3.0, (g_mag - 8.5) / 3.0), 0.3, 1.0)
        else:
            self._prev_acc_g = None

        kerb = 0.0
        if susp is not None:
            if self._prev_susp is not None and spd_kmh >= 10.0:
                max_ds = max(abs(susp[i] - self._prev_susp[i]) for i in range(4))
                if max_ds > 0.004:
                    kerb = _clamp((max_ds - 0.004) / 0.014, 0.2, 1.0)
            self._prev_susp = susp
        else:
            self._prev_susp = None

        understeer = 0.0
        if spd_kmh > 30.0 and brk < 0.25 and fslip > 1.15:
            understeer = _clamp((fslip - 1.15) / 0.85, 0.3, 1.0)

        sample["lk"] = round(lockup, 3)
        sample["ws"] = round(wheelspin, 3)
        sample["spd"] = round(spd_kmh, 1)
        sample["cr"] = round(crash, 3)
        sample["to"] = tyres_out
        sample["kb"] = round(kerb, 3)
        sample["us"] = round(understeer, 3)
        return sample

    def start(self) -> None:
        port_specs = [
            (RPM_FORZA_PORT, "forza"),
            (RPM_F1_PORT, "f1"),
            (RPM_DIRT_PORT, "dirt"),
            *((p, "outgauge") for p in RPM_OUTGAUGE_PORTS),
        ]
        seen = set()
        for port, kind in port_specs:
            if port in seen:
                continue
            seen.add(port)
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                sock.bind((RPM_UDP_HOST, port))
                sock.setblocking(False)
                self._sockets[sock] = kind
                self.bound_ports.append(port)
            except OSError as exc:
                sock.close()
                note = f"{port} ({exc.strerror or exc})"
                self.skipped_ports.append(note)
                print(f"  [!] RPM UDP port {note} unavailable — skipped")
        if self._sockets:
            self._stop.clear()
            self._thread = threading.Thread(target=self._udp_loop, name="rpm-udp", daemon=True)
            self._thread.start()

    def close(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=1.0)
            self._thread = None
        for sock in list(self._sockets):
            try:
                sock.close()
            except Exception:
                pass
        self._sockets.clear()

    def _udp_loop(self) -> None:
        socks = list(self._sockets.keys())
        while not self._stop.is_set() and socks:
            try:
                readable, _, _ = select.select(socks, [], [], 0.25)
            except (OSError, ValueError):
                break
            for sock in readable:
                kind = self._sockets.get(sock)
                latest_sample = None
                while True:
                    try:
                        data, _ = sock.recvfrom(2048)
                    except BlockingIOError:
                        break
                    except OSError:
                        break
                    if not self.telemetry_active():
                        continue
                    sample = self._parse_udp(kind, data)
                    if sample is not None:
                        latest_sample = sample
                if latest_sample is not None:
                    with self._lock:
                        self._last_udp_sample = latest_sample
                        self._last_udp_time = time.monotonic()

    def _parse_udp(self, kind: str | None, data: bytes) -> dict | None:
        if kind == "forza":
            return parse_forza_packet(data)
        if kind == "f1":
            res = parse_f1_packet(data, self._f1_state)
            if res is None:
                return parse_dirt_packet(data)
            return res
        if kind == "dirt":
            res = parse_dirt_packet(data)
            if res is None:
                return parse_f1_packet(data, self._f1_state)
            return res
        if kind == "outgauge":
            return parse_outgauge_packet(data, self._outgauge_peak)
        return None

    def sample(self) -> dict:
        if not self.telemetry_active():
            self.reset_pedal_history()
            return _normalize_rpm_sample("", 0.0, 0.0, active=False)
        ac = read_ac_shared_memory()
        if ac is not None and ac.get("active"):
            return self._finalize_sample(ac)
        with self._lock:
            udp = self._last_udp_sample
            udp_t = self._last_udp_time
        if udp is not None and (time.monotonic() - udp_t) <= RPM_STALE_S:
            return self._finalize_sample(dict(udp))
        if ac is not None:
            return self._finalize_sample(ac)
        return self._finalize_sample(_normalize_rpm_sample("", 0.0, 0.0, active=False))


rpm_engine = RpmTelemetryEngine()


def rpm_status_message(sample: dict | None = None) -> str:
    active = bool(sample and sample.get("active"))
    src = sample.get("src", "") if active else ""
    return json.dumps({
        "type": "rpm_status",
        "available": True,
        "active": active,
        "source": src,
        "ports": list(rpm_engine.bound_ports),
        "skipped": list(rpm_engine.skipped_ports),
    }, separators=(",", ":"))


async def rpm_loop():
    """Stream RPM light telemetry to the phone at RPM_HZ while enabled."""
    period = 1.0 / RPM_HZ
    last_active = False
    last_status = None
    while True:
        await asyncio.sleep(period)
        try:
            ws = controller.ws
            if ws is None or not rpm_engine.telemetry_active():
                rpm_engine.reset_pedal_history()
                controller.rpm_text = ""
                last_active = False
                last_status = None
                continue
            sample = rpm_engine.sample()
            active = bool(sample.get("active"))
            status = (id(ws), active, sample.get("src", "") if active else "", tuple(rpm_engine.skipped_ports))
            if status != last_status:
                last_status = status
                await ws.send(rpm_status_message(sample))
            if active or last_active:
                msg = {"type": "rpm", **sample}
                await ws.send(json.dumps(msg, separators=(",", ":")))
                last_active = active
            if controller.rpm_enabled and active:
                controller.rpm_text = f"  RPM {sample['rpm']:5d}/{sample['max']:5d} ({sample['src']})"
            else:
                controller.rpm_text = ""
        except websockets.exceptions.ConnectionClosed:
            last_active = False
            last_status = None
        except Exception:
            traceback.print_exc()


# =====================================================================
# Keyboard (custom buttons)
# =====================================================================

def apply_custom_keys(custom_keys: dict) -> None:
    states = controller.custom_key_states
    for name, pressed in custom_keys.items():
        pressed = bool(pressed)
        if states.get(name, False) == pressed:
            continue
        resolved = resolve_key(name)
        if resolved is None:
            continue
        (keyboard.press if pressed else keyboard.release)(resolved)
        states[name] = pressed


def release_all_keys() -> None:
    for name, pressed in list(controller.custom_key_states.items()):
        if pressed:
            try:
                keyboard.release(resolve_key(name))
            except Exception:
                pass
        controller.custom_key_states[name] = False


def release_all_forza_buttons() -> None:
    if vjoy:
        for btn_id in list(controller.forza_buttons.keys()):
            try:
                vjoy.set_btn(btn_id, False)
            except Exception:
                pass
        try:
            vjoy.set_pov(1, -1)
        except Exception:
            pass
    controller.forza_buttons = {}


def release_all_normal_buttons() -> None:
    if vjoy:
        for btn_id in list(controller.normal_vjoy_buttons.keys()):
            try:
                vjoy.set_btn(btn_id, False)
            except Exception:
                pass
        try:
            vjoy.set_pov(1, -1)
        except Exception:
            pass
    controller.normal_vjoy_buttons = {}


def release_all_xbox_buttons() -> None:
    controller.xbox_buttons = {}
    if xbox_pad and xbox_pad.attached:
        try:
            xbox_pad.reset()
        except Exception:
            pass


def reset_dpad_state() -> None:
    controller.dpad = {"up": False, "down": False, "left": False, "right": False}


def neutralize_vjoy() -> None:
    if vjoy is None:
        return
    release_all_forza_buttons()
    release_all_normal_buttons()
    try:
        if controller.forza_mode:
            vjoy.set_axis(FORZA_STEER_AXIS, 0.5)
            vjoy.set_axis(FORZA_THROTTLE_AXIS, 1.0)
            vjoy.set_axis(FORZA_BRAKE_AXIS, 1.0)
            vjoy.set_axis(FORZA_CLUTCH_AXIS, 1.0)
            if FORZA_HANDBRAKE_AXIS in vjoy.max:
                vjoy.set_axis(FORZA_HANDBRAKE_AXIS, 0.0)
        else:
            if STEER_AXIS in vjoy.max:
                vjoy.set_axis(STEER_AXIS, 0.5)
            if THROTTLE_AXIS in vjoy.max:
                vjoy.set_axis(THROTTLE_AXIS, 0.0)
            if BRAKE_AXIS in vjoy.max:
                vjoy.set_axis(BRAKE_AXIS, 0.0)
            if CLUTCH_AXIS in vjoy.max:
                vjoy.set_axis(CLUTCH_AXIS, 0.0)
    except Exception:
        pass


def toggle_injection() -> None:
    controller.injection_enabled = not controller.injection_enabled
    if controller.injection_enabled:
        target = "virtual Xbox 360 controller" if controller.controller_mode else "vJoy device"
        print(f"\n[{PAUSE_HOTKEY_NAME}] ENGAGED — phone controls the {target}")
    else:
        reset_dpad_state()
        release_all_keys()
        release_all_forza_buttons()
        release_all_normal_buttons()
        release_all_xbox_buttons()
        print(f"\n[{PAUSE_HOTKEY_NAME}] PAUSED — wheel centered, pedals released")


# =====================================================================
# Global pause/resume hotkey
# =====================================================================

user32 = ctypes.windll.user32
WM_HOTKEY = 0x0312
_HOTKEY_ID = 1


def _hotkey_listener():
    if not user32.RegisterHotKey(None, _HOTKEY_ID, 0, PAUSE_HOTKEY_VK):
        print(f"[!] Could not register the {PAUSE_HOTKEY_NAME} hotkey — another app may be using it.")
        return
    try:
        msg = wintypes.MSG()
        while True:
            ret = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret == 0:
                break
            if msg.message == WM_HOTKEY and msg.wParam == _HOTKEY_ID:
                toggle_injection()
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
    finally:
        user32.UnregisterHotKey(None, _HOTKEY_ID)


def start_hotkey_listener() -> None:
    threading.Thread(target=_hotkey_listener, daemon=True).start()


# =====================================================================
# Watchdog
# =====================================================================

async def watchdog():
    while True:
        await asyncio.sleep(0.1)
        if controller.connected_addr and (time.time() - controller.last_update) > WATCHDOG_TIMEOUT:
            print("\n[!] No signal for {:.1f}s — centering wheel and releasing inputs".format(WATCHDOG_TIMEOUT))
            reset_dpad_state()
            release_all_keys()
            release_all_forza_buttons()
            release_all_normal_buttons()
            release_all_xbox_buttons()
            controller.connected_addr = None


# =====================================================================
# WebSocket handler
# =====================================================================

async def _send_json(websocket, payload: dict) -> None:
    await websocket.send(json.dumps(payload, separators=(",", ":")))


_last_status_len = 0


def _format_status_line(steer: float, out_steer: float, out_throttle: float, out_brake: float,
                        out_clutch: float, btn_display: str, ffb_text: str, status: str,
                        max_cols: int, compact_btn: str = "", compact_ffb: str = "",
                        compact_status: str = "") -> str:
    """Format the live single-line status readout so it never exceeds max_cols."""
    full = (
        f"STEER {steer:+.2f} -> {out_steer:+.2f}  "
        f"THR {out_throttle*100:3.0f}%  BRK {out_brake*100:3.0f}%  CLT {out_clutch*100:3.0f}%  "
        f"{btn_display}{ffb_text}{status}"
    )
    if len(full) <= max_cols:
        return full
    btn = compact_btn if compact_btn else btn_display
    ffb = compact_ffb if compact_ffb else ffb_text
    st = compact_status if compact_status else status
    compact = (
        f"S{steer:+.2f}>{out_steer:+.2f} "
        f"T{out_throttle*100:3.0f}% B{out_brake*100:3.0f}% C{out_clutch*100:3.0f}% "
        f"{btn}{ffb}{st}"
    )
    return compact if len(compact) <= max_cols else compact[:max_cols]


def _write_status_line(steer: float, out_steer: float, out_throttle: float, out_brake: float,
                       out_clutch: float, btn_display: str, ffb_text: str, status: str,
                       compact_btn: str = "", compact_ffb: str = "",
                       compact_status: str = "") -> None:
    """Overwrite the console status line in place without wrapping past the terminal width."""
    global _last_status_len
    cols = shutil.get_terminal_size(fallback=(80, 24)).columns
    max_cols = max(1, cols - 1)
    line = _format_status_line(
        steer, out_steer, out_throttle, out_brake, out_clutch,
        btn_display, ffb_text, status, max_cols,
        compact_btn=compact_btn, compact_ffb=compact_ffb, compact_status=compact_status,
    )
    pad = max(0, min(_last_status_len, max_cols) - len(line))
    print(f"\r{line}{' ' * pad}", end="", flush=True)
    _last_status_len = len(line)


async def handle_control_message(websocket, data: dict) -> None:
    msg_type = data.get("type")
    if msg_type == "config":
        if controller.ws is not websocket:
            return
        wanted_ffb = bool(data.get("ffb", False))
        if wanted_ffb != controller.ffb_enabled:
            controller.ffb_enabled = wanted_ffb
            print(f"\n[FFB] phone switched to {'FORCE FEEDBACK' if wanted_ffb else 'NORMAL'} mode")
        has_ctrl = "controller" in data
        has_forza = "forza" in data
        wanted_controller = bool(data.get("controller", controller.controller_mode))
        wanted_forza = bool(data.get("forza", controller.forza_mode))
        if wanted_controller and wanted_forza:
            if has_forza and not has_ctrl:
                wanted_controller = False
            else:
                wanted_forza = False
        if "controller_rumble" in data:
            controller.controller_rumble_enabled = bool(data.get("controller_rumble"))
        if "rpm_lights" in data:
            wanted_rpm = bool(data.get("rpm_lights"))
            if wanted_rpm != controller.rpm_enabled:
                controller.rpm_enabled = wanted_rpm
                print(f"\n[RPM] RPM lights {'ENABLED' if wanted_rpm else 'DISABLED'}")
                await websocket.send(rpm_status_message(rpm_engine.sample() if rpm_engine.telemetry_active() else None))
        if "pedal_rumble" in data:
            wanted_pr = bool(data.get("pedal_rumble"))
            if wanted_pr != controller.pedal_rumble_enabled:
                controller.pedal_rumble_enabled = wanted_pr
                print(f"\n[RUMBLE] Pedal rumble {'ENABLED' if wanted_pr else 'DISABLED'}")
                await websocket.send(rpm_status_message(rpm_engine.sample() if rpm_engine.telemetry_active() else None))
        if "reverse_pedals" in data and isinstance(data.get("reverse_pedals"), dict):
            rp = data["reverse_pedals"]
            controller.reverse_pedals = {
                "throttle": bool(rp.get("throttle", False)),
                "brake": bool(rp.get("brake", False)),
                "clutch": bool(rp.get("clutch", False)),
            }
        if "keyboard_bindings" in data:
            wanted_kb = bool(data.get("keyboard_bindings"))
            if wanted_kb != controller.keyboard_bindings:
                controller.keyboard_bindings = wanted_kb
                print(f"\n[KEYS] Normal mode Keyboard Bindings {'ENABLED (pynput)' if wanted_kb else 'DISABLED (vJoy buttons)'}")
                if wanted_kb:
                    release_all_normal_buttons()
                else:
                    release_all_keys()
        if wanted_controller != controller.controller_mode:
            controller.controller_mode = wanted_controller
            print(f"\n[X360] Controller mode {'ENABLED' if wanted_controller else 'DISABLED'}")
            release_all_keys()
            if controller.controller_mode:
                controller.forza_mode = False
                neutralize_vjoy()
                controller.handbrake = 0.0
                if xbox_pad is not None:
                    xbox_pad.connect(force=True)
            else:
                release_all_xbox_buttons()
                if xbox_pad is not None:
                    xbox_pad.disconnect()
            await websocket.send(controller_status_message())
        elif wanted_controller and xbox_pad is not None and not xbox_pad.attached:
            xbox_pad.connect(force=True)
            await websocket.send(controller_status_message())
        if wanted_forza != controller.forza_mode:
            controller.forza_mode = wanted_forza
            print(f"\n[FORZA] Forza mode {'ENABLED' if wanted_forza else 'DISABLED'}")
            if controller.forza_mode:
                release_all_normal_buttons()
                release_all_keys()
            else:
                release_all_forza_buttons()
        if "ffb_effects" in data and isinstance(data["ffb_effects"], dict):
            controller.ffb_effects = {str(k): bool(v) for k, v in data["ffb_effects"].items()}
        if "ffb_effect_intensities" in data and isinstance(data["ffb_effect_intensities"], dict):
            intensities = {}
            for k, v in data["ffb_effect_intensities"].items():
                try:
                    val = float(v)
                except (TypeError, ValueError):
                    continue
                if math.isfinite(val):
                    intensities[str(k)] = _clamp(val, 0.0, 2.0)
            controller.ffb_effect_intensities = intensities
        return

    if msg_type == "list_users":
        await _send_json(websocket, {
            "type": "users_list",
            "users": settings_db.list_usernames(),
        })
        return

    if msg_type == "user_login":
        username = data.get("username", "")
        try:
            profile = settings_db.login_user(username)
        except ValueError as exc:
            await _send_json(websocket, {
                "type": "user_error",
                "action": "login",
                "error": str(exc),
            })
            return
        if controller.ws is websocket:
            controller.current_user = profile["username"]
        note = "created new profile" if profile["is_new"] else "loaded profile"
        print(f"\n[USER] {profile['username']} ({note})")
        await _send_json(websocket, {
            "type": "user_profile",
            "username": profile["username"],
            "is_new": profile["is_new"],
            "settings": profile["settings"],
        })
        await _send_json(websocket, {
            "type": "users_list",
            "users": settings_db.list_usernames(),
        })
        return

    if msg_type == "user_settings_save":
        target_user = data.get("username") or controller.current_user
        settings_payload = data.get("settings")
        replace = bool(data.get("replace", False))
        if not target_user:
            await _send_json(websocket, {
                "type": "user_error",
                "action": "save",
                "error": "No active user profile selected.",
            })
            return
        try:
            saved = settings_db.save_user_settings(target_user, settings_payload, replace=replace)
        except ValueError as exc:
            await _send_json(websocket, {
                "type": "user_error",
                "action": "save",
                "error": str(exc),
            })
            return
        if controller.ws is websocket:
            controller.current_user = saved["username"]
        await _send_json(websocket, {
            "type": "user_settings_saved",
            "username": saved["username"],
            "ok": True,
        })
        return

    if msg_type == "user_rename":
        old_username = data.get("old_username") or controller.current_user or ""
        new_username = data.get("new_username", "")
        if not old_username:
            await _send_json(websocket, {
                "type": "user_error",
                "action": "rename",
                "error": "No user profile selected to rename.",
            })
            return
        try:
            renamed = settings_db.rename_user(old_username, new_username)
        except ValueError as exc:
            await _send_json(websocket, {
                "type": "user_error",
                "action": "rename",
                "old_username": old_username,
                "error": str(exc),
            })
            await _send_json(websocket, {
                "type": "users_list",
                "users": settings_db.list_usernames(),
            })
            return

        if controller.current_user:
            try:
                cur_key, _ = normalize_username(controller.current_user)
                old_key, _ = normalize_username(renamed["old_username"])
                if cur_key == old_key:
                    controller.current_user = renamed["username"]
            except ValueError:
                pass

        if renamed["changed"]:
            print(f"\n[USER] Renamed profile '{renamed['old_username']}' -> '{renamed['username']}'")
        await _send_json(websocket, {
            "type": "user_renamed",
            "old_username": renamed["old_username"],
            "username": renamed["username"],
            "changed": renamed["changed"],
        })
        await _send_json(websocket, {
            "type": "users_list",
            "users": settings_db.list_usernames(),
        })
        return


async def handle_client(websocket):
    global _last_status_len
    addr = websocket.remote_address
    print(f"\n[+] Phone connected: {addr}")
    _last_status_len = 0
    controller.connected_addr = addr
    controller.ws = websocket
    controller.ffb_enabled = False      # until this phone says otherwise (it sends its mode right after connecting)
    controller.ffb_effects = {}
    controller.ffb_effect_intensities = {}
    controller.ffb_text = ""
    controller.ffb_short = ""
    controller.rpm_enabled = False
    controller.pedal_rumble_enabled = False
    controller.reverse_pedals = {"throttle": False, "brake": False, "clutch": False}
    controller.rpm_text = ""
    rpm_engine.reset_pedal_history()
    controller.normal_vjoy_buttons = {}
    controller.keyboard_bindings = False
    controller.current_user = None
    try:
        try:
            await _send_json(websocket, {
                "type": "users_list",
                "users": settings_db.list_usernames(),
            })
        except Exception:
            pass

        async for message in websocket:
            try:
                data = json.loads(message)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue

            if "type" in data:              # a control message from the phone, not a telemetry frame
                await handle_control_message(websocket, data)
                continue

            if controller.ws is not websocket:
                continue

            steer = float(data.get("Normalized_Steering", 0.0))
            custom_keys = data.get("Custom_Keys", {})
            if not isinstance(custom_keys, dict):
                custom_keys = {}

            normal_kb_active = not controller.forza_mode and not controller.controller_mode and controller.keyboard_bindings
            horn_state = data.get("Horn_State")
            if horn_state is not None and normal_kb_active:
                if horn_state:
                    custom_keys["h"] = True
                elif "h" not in custom_keys and controller.custom_key_states.get("h", False):
                    custom_keys["h"] = False

            left_ind_state = data.get("Left_Indicator_State")
            if left_ind_state is not None and normal_kb_active:
                if left_ind_state:
                    custom_keys["9"] = True
                elif "9" not in custom_keys and controller.custom_key_states.get("9", False):
                    custom_keys["9"] = False

            right_ind_state = data.get("Right_Indicator_State")
            if right_ind_state is not None and normal_kb_active:
                if right_ind_state:
                    custom_keys["0"] = True
                elif "0" not in custom_keys and controller.custom_key_states.get("0", False):
                    custom_keys["0"] = False

            flash_state = data.get("Light_Flash_State")
            if flash_state is not None and normal_kb_active:
                if flash_state:
                    custom_keys["6"] = True
                elif "6" not in custom_keys and controller.custom_key_states.get("6", False):
                    custom_keys["6"] = False

            light_state = data.get("Light_State")
            if light_state is not None and normal_kb_active:
                if light_state:
                    custom_keys["7"] = True
                elif "7" not in custom_keys and controller.custom_key_states.get("7", False):
                    custom_keys["7"] = False

            wiper_state = data.get("Wiper_State")
            if wiper_state is not None and normal_kb_active:
                if wiper_state:
                    custom_keys["8"] = True
                elif "8" not in custom_keys and controller.custom_key_states.get("8", False):
                    custom_keys["8"] = False

            dpad_raw = data.get("Dpad_State")
            if isinstance(dpad_raw, dict):
                controller.dpad = {
                    "up": bool(dpad_raw.get("up", False)),
                    "down": bool(dpad_raw.get("down", False)),
                    "left": bool(dpad_raw.get("left", False)),
                    "right": bool(dpad_raw.get("right", False)),
                }

            controller.steering = steer
            controller.throttle = _clamp(float(data.get("Throttle_Value", 1.0 if data.get("Throttle_State", False) else 0.0)), 0.0, 1.0)
            controller.brake = _clamp(float(data.get("Brake_Value", 1.0 if data.get("Brake_State", False) else 0.0)), 0.0, 1.0)
            controller.clutch = _clamp(float(data.get("Clutch_Value", 1.0 if data.get("Clutch_State", False) else 0.0)), 0.0, 1.0)
            controller.handbrake = float(data.get("Handbrake_Value", 1.0 if data.get("Handbrake_State", False) else 0.0))
            controller.pedal_direct = bool(data.get("Pedal_Direct", False))
            forza_btns = data.get("Forza_Buttons", {})
            if isinstance(forza_btns, dict):
                controller.forza_buttons = {int(k): bool(v) for k, v in forza_btns.items() if str(k).isdigit()}
            vjoy_btns = data.get("VJoy_Buttons")
            if isinstance(vjoy_btns, dict):
                new_normal_map = {int(k): bool(v) for k, v in vjoy_btns.items() if str(k).isdigit()}
                if vjoy:
                    for old_id, was_on in list(controller.normal_vjoy_buttons.items()):
                        if was_on and not new_normal_map.get(old_id, False):
                            try:
                                vjoy.set_btn(old_id, False)
                            except Exception:
                                pass
                controller.normal_vjoy_buttons = new_normal_map
            elif not controller.forza_mode and not controller.controller_mode and controller.keyboard_bindings:
                release_all_normal_buttons()
            ctrl_btns = data.get("Controller_Buttons", {})
            if isinstance(ctrl_btns, dict):
                controller.xbox_buttons = {
                    str(k).strip().lower(): bool(v)
                    for k, v in ctrl_btns.items()
                    if str(k).strip().lower() in XUSB_BUTTON_BITS
                }
            elif controller.controller_mode:
                controller.xbox_buttons = {}
            controller.connected_addr = addr
            controller.last_update = time.time()

            if controller.injection_enabled:
                try:
                    if controller.forza_mode or controller.controller_mode or controller.keyboard_bindings:
                        apply_custom_keys(custom_keys)
                    else:
                        release_all_keys()
                except Exception:
                    traceback.print_exc()
                status = ""
            else:
                status = f" PAUSED — press {PAUSE_HOTKEY_NAME} to engage"

            active_keys = ",".join(k.upper() for k, v in custom_keys.items() if v) or "-"
            if controller.controller_mode:
                mask = _buttons_to_mask(controller.xbox_buttons)
                for d_key in ("up", "down", "left", "right"):
                    if controller.dpad.get(d_key):
                        mask |= XUSB_BUTTON_BITS[d_key]
                if controller.clutch > 0.0:
                    mask |= XUSB_BUTTON_BITS["a"]
                active_x = ",".join(_mask_to_names(mask)) or "-"
                btn_display = f"X360 [{active_x}]"
                compact_btn = f"X[{active_x}]"
                if active_keys != "-":
                    btn_display += f" KEYS [{active_keys}]"
                    compact_btn += f"K[{active_keys}]"
                ffb_text = controller.rumble_text
                compact_ffb = controller.rumble_short
            elif controller.forza_mode:
                forza_parts = [f"B{k}" for k, v in controller.forza_buttons.items() if v]
                _, pov_label = _dpad_to_pov(controller.dpad)
                if pov_label:
                    forza_parts.append(f"DPAD:{pov_label}")
                active_forza = ",".join(forza_parts) or "-"
                btn_display = f"FORZA [{active_forza}]"
                compact_btn = f"FZ[{active_forza}]"
                if active_keys != "-":
                    btn_display += f" KEYS [{active_keys}]"
                    compact_btn += f"K[{active_keys}]"
                ffb_text = controller.ffb_text if controller.ffb_enabled else ""
                compact_ffb = controller.ffb_short if controller.ffb_enabled else ""
            else:
                _, pov_label = _dpad_to_pov(controller.dpad)
                if controller.keyboard_bindings:
                    if pov_label:
                        btn_display = f"KEYS [{active_keys}] DPAD:{pov_label}"
                        compact_btn = f"[{active_keys}] D:{pov_label}"
                    else:
                        btn_display = f"KEYS [{active_keys}]"
                        compact_btn = f"[{active_keys}]"
                else:
                    vjoy_parts = [f"B{k}" for k, v in sorted(controller.normal_vjoy_buttons.items()) if v]
                    if pov_label:
                        vjoy_parts.append(f"DPAD:{pov_label}")
                    active_vjoy = ",".join(vjoy_parts) or "-"
                    btn_display = f"VJOY [{active_vjoy}]"
                    compact_btn = f"V[{active_vjoy}]"
                ffb_text = controller.ffb_text if controller.ffb_enabled else ""
                compact_ffb = controller.ffb_short if controller.ffb_enabled else ""
            compact_status = "" if controller.injection_enabled else " PAUSED"
            _write_status_line(
                steer, controller.out_steer,
                controller.out_throttle, controller.out_brake, controller.out_clutch,
                btn_display, ffb_text, status,
                compact_btn=compact_btn, compact_ffb=compact_ffb, compact_status=compact_status,
            )
    except websockets.exceptions.ConnectionClosed:
        pass
    finally:
        print(f"\n[-] Phone disconnected: {addr}")
        _last_status_len = 0
        if controller.ws is websocket:
            reset_dpad_state()
            release_all_keys()
            release_all_forza_buttons()
            release_all_normal_buttons()
            release_all_xbox_buttons()
            controller.connected_addr = None
            controller.ws = None
            controller.ffb_enabled = False
            controller.ffb_effects = {}
            controller.ffb_effect_intensities = {}
            controller.ffb_text = ""
            controller.ffb_short = ""
            controller.rumble_text = ""
            controller.rumble_short = ""
            controller.rpm_enabled = False
            controller.pedal_rumble_enabled = False
            controller.reverse_pedals = {"throttle": False, "brake": False, "clutch": False}
            controller.rpm_text = ""
            rpm_engine.reset_pedal_history()
            controller.current_user = None
            # Reset Forza state
            controller.handbrake = 0.0


# =====================================================================
# Static file server & TLS
# =====================================================================

def load_tls() -> "ssl.SSLContext | None":
    here = Path(__file__).resolve().parent
    cert, key = here / "cert.pem", here / "key.pem"
    if not cert.exists() and not key.exists():
        return None                       # no cert -> plain http/ws, as before
    if not (cert.exists() and key.exists()):
        missing = "key.pem" if cert.exists() else "cert.pem"
        print(f"[TLS] WARNING: missing {missing} next to server.py — falling back to plain HTTP/WS.")
        return None
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    return ctx


class _SteeringHTTPServer(http.server.ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        if isinstance(exc, ssl.SSLError):
            print(f"\n[TLS] HTTP handshake note from {client_address[0]}: {exc.reason or exc}")
            return
        super().handle_error(request, client_address)


def _make_http_handler(directory: Path, tls_enabled: bool = False):
    class SteeringHTTPHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(directory), **kwargs)

        def end_headers(self):
            req_path = self.path.split("?", 1)[0]
            if req_path in ("/", "/index.html"):
                self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def do_GET(self):
            req_path = self.path.split("?", 1)[0]
            if req_path == "/api/info":
                payload = json.dumps({
                    "ws_port": WS_PORT,
                    "tls": tls_enabled,
                    "users": settings_db.list_usernames(),
                    "vjoy_available": vjoy is not None,
                    "vigem_available": bool(xbox_pad and (xbox_pad.available or xbox_pad.attached)),
                }).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
                return
            super().do_GET()

    return SteeringHTTPHandler


def start_http_server(directory: Path, tls: "ssl.SSLContext | None" = None) -> http.server.ThreadingHTTPServer:
    handler = _make_http_handler(directory, tls_enabled=bool(tls))
    httpd = _SteeringHTTPServer(("0.0.0.0", HTTP_PORT), handler)
    if tls:
        httpd.socket = tls.wrap_socket(httpd.socket, server_side=True, do_handshake_on_connect=False)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return httpd


# =====================================================================
# Entry point
# =====================================================================

def format_startup_banner(local_ip: str, tls: bool, ffb_ready: bool, ffb_reason: str = "") -> str:
    """Format the startup connection and status banner shown when the server boots."""
    http_scheme = "https" if tls else "http"
    base_url = f"{http_scheme}://{local_ip}:{HTTP_PORT}/"
    direct_url = f"{base_url}?host={local_ip}&port={WS_PORT}"
    tls_status = (
        "Enabled (HTTPS/WSS — mobile gyro ready)"
        if tls else
        "Disabled (HTTP/WS — add cert.pem & key.pem for gyro)"
    )
    if vjoy is not None:
        pov_mode = vjoy.pov_mode.get(1, "none")
        vjoy_status = f"Device {VJOY_DEVICE_ID} (Steer={STEER_AXIS}, Throttle={THROTTLE_AXIS}, Brake={BRAKE_AXIS}, Clutch={CLUTCH_AXIS}, POV1={pov_mode})"
    else:
        vjoy_status = f"Unavailable ({vjoy_reason or 'not installed'})"
    if xbox_pad is not None and (xbox_pad.available or xbox_pad.attached):
        state_note = "attached" if xbox_pad.attached else "ready — enable Controller Mode in app"
        vigem_status = f"{xbox_pad.backend} ({state_note})"
    else:
        vigem_status = f"Unavailable ({xbox_pad.reason if xbox_pad else 'not initialized'})"
    ffb_status = (
        "Ready (enable in app settings)"
        if ffb_ready else
        f"Unavailable ({ffb_reason})"
    )
    rpm_ports = ", ".join(str(p) for p in rpm_engine.bound_ports) or "none"
    rpm_status = f"Auto (AC/ACC SHM | UDP {rpm_ports})"
    if rpm_engine.skipped_ports:
        rpm_status += f" [skipped: {', '.join(rpm_engine.skipped_ports)}]"
    divider = "=" * 64
    rule = "-" * 64
    lines = [
        divider,
        "  KyberLink — Steering & Xbox 360 Controller Server",
        divider,
        "",
        "  Direct Link (auto-connect):",
        f"    {direct_url}",
        "",
        "  Alternative (short URL / manual):",
        f"    URL:  {base_url}",
        f"    Host: {local_ip}  |  Port: {WS_PORT}",
        "",
        rule,
        f"  vJoy:     {vjoy_status}",
        f"  X360:     {vigem_status}",
        f"  FFB:      {ffb_status}",
        f"  RPM:      {rpm_status}",
        f"  TLS:      {tls_status}",
        f"  Profiles: {SETTINGS_FILE}",
        rule,
        f"  {PAUSE_HOTKEY_NAME}: Engage / Pause  |  Ctrl+C: Stop",
        divider,
    ]
    return "\n".join(lines)


async def main():
    global vjoy, xbox_pad, ffb_bridge, vjoy_reason
    script_dir = Path(__file__).resolve().parent
    if not (script_dir / "index.html").exists():
        print(f"WARNING: index.html not found in {script_dir} — the phone won't have anything to load.")
    settings_db.ensure_file()

    try:
        vjoy = VJoy(VJOY_DEVICE_ID)
        vjoy_reason = ""
        for axis in {STEER_AXIS, THROTTLE_AXIS, BRAKE_AXIS, CLUTCH_AXIS,
                     FORZA_THROTTLE_AXIS, FORZA_BRAKE_AXIS, FORZA_CLUTCH_AXIS, FORZA_HANDBRAKE_AXIS}:
            try:
                vjoy.init_axis(axis)
            except VJoyError as e:
                print(f"  [!] Axis {axis}: {e}")
        try:
            vjoy.init_pov(1)
        except VJoyError as e:
            print(f"  [!] POV 1: {e}")
    except VJoyError as e:
        vjoy = None
        vjoy_reason = str(e)
        print(f"  [!] vJoy unavailable: {vjoy_reason}")

    xbox_pad = VirtualXbox360()
    if not xbox_pad.available:
        print(f"  [!] Controller Mode (ViGEm) unavailable: {xbox_pad.reason}")

    if vjoy is None and not xbox_pad.available:
        print("ERROR: Neither vJoy nor ViGEm (ViGEmClient.dll / vgamepad) is available.")
        sys.exit(1)

    if vjoy is None and xbox_pad.available:
        controller.controller_mode = True
        controller.forza_mode = False
        xbox_pad.connect(force=True)
    elif controller.controller_mode and xbox_pad.available:
        xbox_pad.connect(force=True)

    # Windows timers default to ~15.6ms; ask for 1ms so the 120Hz loop is real.
    try:
        ctypes.windll.winmm.timeBeginPeriod(1)
    except Exception:
        pass

    # Start with a centered wheel and released pedals.
    # Initialise Forza axes first so normal mode defaults aren't overwritten when FORZA_MODE_DEFAULT is False.
    if vjoy is not None:
        try:
            vjoy.set_axis(FORZA_THROTTLE_AXIS, 1.0)
            vjoy.set_axis(FORZA_BRAKE_AXIS, 1.0)
            vjoy.set_axis(FORZA_CLUTCH_AXIS, 1.0)
            vjoy.set_axis(FORZA_HANDBRAKE_AXIS, 0.0)
        except Exception:
            pass
        if not FORZA_MODE_DEFAULT:
            vjoy.set_axis(STEER_AXIS, 0.5)
            vjoy.set_axis(THROTTLE_AXIS, 0.0)
            vjoy.set_axis(BRAKE_AXIS, 0.0)
            vjoy.set_axis(CLUTCH_AXIS, 0.0)
        else:
            vjoy.set_axis(FORZA_STEER_AXIS, 0.5)

        # Force feedback is optional: if it can't start, steering and pedals still work.
        ffb_bridge = VJoyFfb(vjoy, ffb_engine)
        try:
            ffb_ready = ffb_bridge.start()
        except Exception as e:
            ffb_bridge.ok, ffb_bridge.reason = False, f"could not start force feedback ({e})"
            ffb_ready = False
        ffb_reason = ffb_bridge.reason
    else:
        ffb_bridge = None
        ffb_ready = False
        ffb_reason = "vJoy unavailable (Controller Mode uses XInput rumble)"

    tls = load_tls()
    rpm_engine.start()
    start_http_server(script_dir, tls)
    start_hotkey_listener()
    local_ip = get_local_ip()

    print(format_startup_banner(local_ip, bool(tls), ffb_ready, ffb_reason))

    asyncio.create_task(output_loop())
    asyncio.create_task(watchdog())
    asyncio.create_task(ffb_loop())
    asyncio.create_task(rpm_loop())
    async with websockets.serve(handle_client, "0.0.0.0", WS_PORT, ssl=tls, max_size=None):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\nShutting down...")
    finally:
        reset_dpad_state()
        release_all_keys()
        release_all_forza_buttons()
        release_all_normal_buttons()
        release_all_xbox_buttons()
        rpm_engine.close()
        if xbox_pad:
            xbox_pad.close()
        if vjoy:
            vjoy.close()
