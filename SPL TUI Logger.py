#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
SPL TUI Logger (Dual-Model)
- Reads audio input via sounddevice (PipeWire/ALSA), computes Vrms_norm (DC removed)
- Outputs TWO dB-like values simultaneously:

  (1) Meter SPL (meter_linear):
        db_meter = a * vrms_norm + b
      Use this to MATCH your physical Sound Level Meter display (Extech, etc.)
      Best for: reporting, compliance-like alignment, "digitizing the meter"

  (2) Energy Index (energy_log):
        db_energy = A * log10(vrms_norm) + B
      Use this as a log-scaled trend/energy indicator (NOT guaranteed to match meter display)
      Best for: trend analysis, event comparison

- Profiles: MIC / LINE (store per-profile calibrations)
- InfluxDB v2 push:
    fields: vrms_norm, peak, clipped, db_meter, db_energy, db_meter_valid, db_energy_valid
    tags: profile, cal_model="dual", plus your custom tags

Keys:
  M/L : switch profile MIC/LINE
  D   : device menu
  ↑/↓ : cycle input devices
  I   : toggle Influx enable
  E   : edit Influx config
  K   : edit calibration numbers manually (both models)
  C   : calibration wizard for Meter Linear (recommended 2-point 94/114)
  G   : calibration wizard for Energy Log (1-point or 2-point)
  X   : clear BOTH calibrations (immediately makes db N/A)
  S   : save config
  Q   : quit

Config path:
  ~/.config/spl_tui_pipewire/config.json
"""

from __future__ import annotations

import curses
import json
import math
import os
import time
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple

import numpy as np
import sounddevice as sd


# -----------------------------
# Config persistence
# -----------------------------

APP_DIR = os.path.join(os.path.expanduser("~"), ".config", "spl_tui_pipewire")
CFG_PATH = os.path.join(APP_DIR, "config.json")


def utc_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def now_ns() -> int:
    return int(time.time() * 1e9)


def _ensure_dir():
    os.makedirs(APP_DIR, exist_ok=True)


def load_config() -> dict:
    _ensure_dir()
    if not os.path.exists(CFG_PATH):
        return {}
    try:
        with open(CFG_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg: dict) -> Tuple[bool, str]:
    _ensure_dir()
    tmp = CFG_PATH + ".tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        os.replace(tmp, CFG_PATH)
        return True, f"Saved: {CFG_PATH}"
    except Exception as e:
        return False, f"Save failed: {e}"


# -----------------------------
# Defaults
# -----------------------------

DEFAULT_SAMPLE_RATE = 48000
DEFAULT_WINDOW_SEC = 1.0
DEFAULT_EMIT_SEC = 1.0
UI_REFRESH_HZ = 10

DEFAULT_CFG = {
    "audio": {
        "samplerate": DEFAULT_SAMPLE_RATE,
        "window_sec": DEFAULT_WINDOW_SEC,
        "emit_sec": DEFAULT_EMIT_SEC,
        "device_index": None,
        "profile": "LINE",
    },
    "profiles": {
        "MIC": {
            "meter_linear": {"a": 0.0, "b": 0.0},
            "energy_log": {"A": 0.0, "B": 0.0},
        },
        "LINE": {
            "meter_linear": {"a": 0.0, "b": 0.0},
            "energy_log": {"A": 0.0, "B": 0.0},
        },
    },
    "influx": {
        "enabled": False,
        "url": "http://127.0.0.1:8086",
        "org": "",
        "bucket": "",
        "token": "",
        "measurement": "sound_level",
        "tags": {
            "site": "lab",
            "room": "bench1",
            "weighting": "A",
            "response": "SLOW",
            "meter": "Extech407730",
        },
    },
}

PROFILE_NOTES = {
    "MIC": "Mic-in may have bias/AGC; prefer LINE. If MIC must be used, disable DSP/AGC and avoid mic-boost.",
    "LINE": "Preferred: true Line-in device. Keep input gain fixed after calibration.",
}


def deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = deep_merge(out[k], v)
        else:
            out[k] = v
    return out


# -----------------------------
# Influx helpers (v2)
# -----------------------------

def esc_tag_value(s: str) -> str:
    return s.replace("\\", r"\\").replace(" ", r"\ ").replace(",", r"\,").replace("=", r"\=")


def to_influx_line(measurement: str, tags: Dict[str, str], fields: Dict[str, object], ts_ns: int) -> str:
    tag_str = ",".join([f"{k}={esc_tag_value(str(v))}" for k, v in tags.items() if v is not None])

    field_parts = []
    for k, v in fields.items():
        if isinstance(v, bool):
            field_parts.append(f"{k}={(1 if v else 0)}i")
        elif isinstance(v, (int, np.integer)):
            field_parts.append(f"{k}={int(v)}i")
        elif isinstance(v, (float, np.floating)):
            if math.isfinite(float(v)):
                field_parts.append(f"{k}={float(v)}")
        elif isinstance(v, str):
            field_parts.append(f'{k}="{v.replace(chr(34), r"\"")}"')

    field_str = ",".join(field_parts)
    if tag_str:
        return f"{measurement},{tag_str} {field_str} {ts_ns}"
    return f"{measurement} {field_str} {ts_ns}"


def influx_write(url_base: str, org: str, bucket: str, token: str, line: str, timeout_sec: float = 5.0) -> Tuple[bool, str]:
    import requests
    write_url = url_base.rstrip("/") + "/api/v2/write"
    params = {"org": org, "bucket": bucket, "precision": "ns"}
    headers = {"Authorization": f"Token {token}", "Content-Type": "text/plain; charset=utf-8"}
    try:
        r = requests.post(write_url, params=params, headers=headers, data=line.encode("utf-8"), timeout=timeout_sec)
        if 200 <= r.status_code < 300:
            return True, "ok"
        return False, f"http {r.status_code}: {r.text[:200]}"
    except Exception as e:
        return False, str(e)


# -----------------------------
# Audio engine (dual model)
# -----------------------------

@dataclass
class AudioStats:
    vrms_norm: float = float("nan")
    peak: float = float("nan")
    clipped: bool = False

    db_meter: float = float("nan")
    db_energy: float = float("nan")
    db_meter_valid: bool = False
    db_energy_valid: bool = False

    last_update_utc: str = ""
    device_name: str = ""
    samplerate: int = DEFAULT_SAMPLE_RATE


class AudioEngine:
    """
    Meter linear:
      db_meter = a*vrms + b

    Energy log:
      db_energy = A*log10(vrms) + B
    """

    def __init__(self, samplerate: int, window_sec: float):
        self.samplerate = samplerate
        self.window_sec = window_sec
        self.window_frames = max(1, int(samplerate * window_sec))

        self._lock = threading.Lock()
        self._stats = AudioStats(samplerate=samplerate)
        self._stream: Optional[sd.InputStream] = None

        self._buf = np.zeros(self.window_frames, dtype=np.float32)
        self._buf_pos = 0

        self.profile_key = "LINE"

        # Calibration params
        self.meter_a = 0.0
        self.meter_b = 0.0
        self.energy_A = 0.0
        self.energy_B = 0.0

        self.last_error = ""

    def get_stats(self) -> AudioStats:
        with self._lock:
            return AudioStats(**self._stats.__dict__)

    def set_profile(self, key: str, meter_a: float, meter_b: float, energy_A: float, energy_B: float):
        self.profile_key = key
        self.meter_a = float(meter_a)
        self.meter_b = float(meter_b)
        self.energy_A = float(energy_A)
        self.energy_B = float(energy_B)

        meter_valid = (self.meter_a != 0.0)  # slope must exist
        energy_valid = (self.energy_A != 0.0)  # slope must exist

        with self._lock:
            self._stats.db_meter_valid = meter_valid
            self._stats.db_energy_valid = energy_valid
            if not meter_valid:
                self._stats.db_meter = float("nan")
            if not energy_valid:
                self._stats.db_energy = float("nan")

    def clear_calibration(self):
        self.meter_a = 0.0
        self.meter_b = 0.0
        self.energy_A = 0.0
        self.energy_B = 0.0
        with self._lock:
            self._stats.db_meter_valid = False
            self._stats.db_energy_valid = False
            self._stats.db_meter = float("nan")
            self._stats.db_energy = float("nan")

    def start(self, device_index: Optional[int]):
        self.stop()

        devname = "default"
        try:
            if device_index is not None:
                devinfo = sd.query_devices(device_index, "input")
                devname = devinfo.get("name", f"dev{device_index}")
        except Exception:
            devname = f"dev{device_index}"

        self._buf[:] = 0.0
        self._buf_pos = 0
        self.last_error = ""

        def callback(indata, frames, time_info, status):
            if status:
                self.last_error = str(status)

            x = indata.astype(np.float32, copy=False)
            if x.ndim == 2 and x.shape[1] > 1:
                x = np.mean(x, axis=1)
            else:
                x = x.reshape(-1)

            n = x.shape[0]
            if n <= 0:
                return

            if n >= self.window_frames:
                x = x[-self.window_frames:]
                n = x.shape[0]

            end = self._buf_pos + n
            if end <= self.window_frames:
                self._buf[self._buf_pos:end] = x
            else:
                first = self.window_frames - self._buf_pos
                self._buf[self._buf_pos:] = x[:first]
                self._buf[: end - self.window_frames] = x[first:]
            self._buf_pos = end % self.window_frames

            # reconstruct chronological window
            if self._buf_pos == 0:
                w = self._buf.copy()
            else:
                w = np.concatenate((self._buf[self._buf_pos:], self._buf[:self._buf_pos])).copy()

            # remove DC offset
            w = w.astype(np.float64, copy=False)
            w = w - np.mean(w)

            vrms = float(np.sqrt(np.mean(w * w)))
            peak = float(np.max(np.abs(w))) if w.size else 0.0
            clipped = peak >= 0.98

            # Meter linear
            meter_valid = (self.meter_a != 0.0) and math.isfinite(vrms)
            if meter_valid:
                db_meter = float(self.meter_a * vrms + self.meter_b)
            else:
                db_meter = float("nan")

            # Energy log
            energy_valid = (self.energy_A != 0.0) and math.isfinite(vrms) and (vrms > 0.0)
            if energy_valid:
                db_energy = float(self.energy_A * math.log10(vrms) + self.energy_B)
            else:
                db_energy = float("nan")

            with self._lock:
                self._stats.vrms_norm = vrms
                self._stats.peak = peak
                self._stats.clipped = bool(clipped)
                self._stats.db_meter = db_meter
                self._stats.db_energy = db_energy
                self._stats.db_meter_valid = meter_valid
                self._stats.db_energy_valid = energy_valid
                self._stats.last_update_utc = utc_iso()
                self._stats.device_name = devname
                self._stats.samplerate = self.samplerate

        try:
            self._stream = sd.InputStream(
                device=device_index,
                channels=1,
                samplerate=self.samplerate,
                dtype="float32",
                blocksize=0,
                callback=callback,
            )
            self._stream.start()
        except Exception as e:
            self.last_error = f"Audio start failed: {e}"
            self._stream = None

    def stop(self):
        try:
            if self._stream is not None:
                self._stream.stop()
                self._stream.close()
        except Exception:
            pass
        self._stream = None


# -----------------------------
# Devices
# -----------------------------

def list_input_devices() -> List[Tuple[int, str]]:
    devs = sd.query_devices()
    out = []
    for i, d in enumerate(devs):
        if d.get("max_input_channels", 0) > 0:
            out.append((i, d.get("name", f"dev{i}")))
    return out


# -----------------------------
# TUI helpers
# -----------------------------

def prompt_line(stdscr, title: str, initial: str, secret: bool = False) -> Optional[str]:
    curses.curs_set(1)
    stdscr.nodelay(False)
    stdscr.timeout(-1)

    buf = list(initial or "")
    pos = len(buf)

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        stdscr.addstr(0, 0, title[: max(0, w - 1)])
        stdscr.addstr(2, 0, "Enter=OK  Esc=Cancel  Backspace=Delete")
        shown = ("*" * len(buf)) if secret else "".join(buf)
        stdscr.addstr(4, 0, shown[: max(0, w - 1)])
        stdscr.move(4, min(pos, max(0, w - 1)))
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == 27:  # ESC
            curses.curs_set(0)
            stdscr.nodelay(True)
            stdscr.timeout(int(1000 / UI_REFRESH_HZ))
            return None
        if ch in (10, 13, curses.KEY_ENTER):
            curses.curs_set(0)
            stdscr.nodelay(True)
            stdscr.timeout(int(1000 / UI_REFRESH_HZ))
            return "".join(buf)
        if ch in (curses.KEY_BACKSPACE, 127, 8):
            if pos > 0:
                buf.pop(pos - 1)
                pos -= 1
            continue
        if ch == curses.KEY_LEFT:
            pos = max(0, pos - 1)
            continue
        if ch == curses.KEY_RIGHT:
            pos = min(len(buf), pos + 1)
            continue
        if 32 <= ch <= 126:
            buf.insert(pos, chr(ch))
            pos += 1


def edit_influx_menu(stdscr, cfg: dict) -> Tuple[bool, str]:
    infl = cfg["influx"]
    fields = [
        ("enabled", "Enabled (true/false)"),
        ("url", "URL (e.g. http://host:8086)"),
        ("org", "Org"),
        ("bucket", "Bucket"),
        ("token", "Token (secret)"),
        ("measurement", "Measurement"),
        ("tags.site", "Tag: site"),
        ("tags.room", "Tag: room"),
        ("tags.weighting", "Tag: weighting (A/C)"),
        ("tags.response", "Tag: response (FAST/SLOW)"),
    ]
    idx = 0

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        stdscr.addstr(0, 0, "InfluxDB Config Editor  (Enter=Edit, S=Save, Esc=Back)")
        stdscr.addstr(1, 0, f"Config file: {CFG_PATH}"[: max(0, w - 1)])

        for i, (key, label) in enumerate(fields):
            mark = "-> " if i == idx else "   "

            if key == "enabled":
                val = str(bool(infl.get("enabled", False))).lower()
            elif key.startswith("tags."):
                tk = key.split(".", 1)[1]
                val = str(infl.get("tags", {}).get(tk, ""))
            else:
                val = str(infl.get(key, ""))

            if key == "token" and val:
                val = "*" * min(len(val), 12)

            line = f"{mark}{label}: {val}"
            if 3 + i < h - 2:
                stdscr.addstr(3 + i, 0, line[: max(0, w - 1)])

        stdscr.addstr(h - 2, 0, "Note: Token stored in plain text in your home config. Protect your account."[: max(0, w - 1)])
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == 27:
            return True, "back"
        if ch in (curses.KEY_UP, ord("k")):
            idx = max(0, idx - 1)
        elif ch in (curses.KEY_DOWN, ord("j")):
            idx = min(len(fields) - 1, idx + 1)
        elif ch in (10, 13, curses.KEY_ENTER):
            key, label = fields[idx]
            if key == "enabled":
                cur = str(bool(infl.get("enabled", False))).lower()
                newv = prompt_line(stdscr, f"Edit {label}", cur, secret=False)
                if newv is not None:
                    infl["enabled"] = (newv.strip().lower() in ("1", "true", "yes", "on"))
            elif key == "token":
                cur = infl.get("token", "")
                newv = prompt_line(stdscr, f"Edit {label}", cur, secret=True)
                if newv is not None:
                    infl["token"] = newv.strip()
            elif key.startswith("tags."):
                tk = key.split(".", 1)[1]
                cur = infl.get("tags", {}).get(tk, "")
                newv = prompt_line(stdscr, f"Edit {label}", str(cur), secret=False)
                if newv is not None:
                    infl.setdefault("tags", {})[tk] = newv.strip()
            else:
                cur = infl.get(key, "")
                newv = prompt_line(stdscr, f"Edit {label}", str(cur), secret=False)
                if newv is not None:
                    infl[key] = newv.strip()

        elif ch in (ord("s"), ord("S")):
            ok, msg = save_config(cfg)
            return ok, msg


def edit_calibration_menu(stdscr, cfg: dict, profile_key: str) -> Tuple[bool, str]:
    prof = cfg["profiles"].setdefault(profile_key, {})
    prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
    prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})

    while True:
        stdscr.erase()
        h, w = stdscr.getmaxyx()

        ml = prof["meter_linear"]
        el = prof["energy_log"]

        stdscr.addstr(0, 0, f"Calibration Editor ({profile_key})  Enter=Edit  X=Clear  S=Save  Esc=Back")
        stdscr.addstr(2, 0, "Meter Linear: db_meter = a*Vrms + b  (match meter display)")
        stdscr.addstr(3, 0, f"  a: {ml.get('a', 0.0)}   b: {ml.get('b', 0.0)}")

        stdscr.addstr(5, 0, "Energy Log:   db_energy = A*log10(Vrms) + B  (trend index)")
        stdscr.addstr(6, 0, f"  A: {el.get('A', 0.0)}   B: {el.get('B', 0.0)}")

        stdscr.addstr(8, 0, "Tips: C = meter wizard, G = energy wizard (from main screen).")
        stdscr.refresh()

        ch = stdscr.getch()
        if ch == 27:
            return True, "back"
        if ch in (ord("x"), ord("X")):
            ml["a"] = 0.0
            ml["b"] = 0.0
            el["A"] = 0.0
            el["B"] = 0.0
            return True, f"Cleared BOTH calibrations for {profile_key} (press S to save)"
        if ch in (10, 13, curses.KEY_ENTER):
            # edit meter a/b
            a0 = str(ml.get("a", 0.0))
            b0 = str(ml.get("b", 0.0))
            a1 = prompt_line(stdscr, f"Edit meter_linear.a ({profile_key})", a0, secret=False)
            if a1 is None:
                continue
            b1 = prompt_line(stdscr, f"Edit meter_linear.b ({profile_key})", b0, secret=False)
            if b1 is None:
                continue

            # edit energy A/B
            A0 = str(el.get("A", 0.0))
            B0 = str(el.get("B", 0.0))
            A1 = prompt_line(stdscr, f"Edit energy_log.A ({profile_key})", A0, secret=False)
            if A1 is None:
                continue
            B1 = prompt_line(stdscr, f"Edit energy_log.B ({profile_key})", B0, secret=False)
            if B1 is None:
                continue

            try:
                ml["a"] = float(a1.strip())
                ml["b"] = float(b1.strip())
                el["A"] = float(A1.strip())
                el["B"] = float(B1.strip())
            except Exception:
                pass

        if ch in (ord("s"), ord("S")):
            ok, msg = save_config(cfg)
            return ok, msg


# -----------------------------
# Calibration Wizards
# -----------------------------

def capture_vrms_avg(engine: AudioEngine, seconds: float = 2.0, sample_hz: float = 20.0) -> Tuple[float, float]:
    n = max(5, int(seconds * sample_hz))
    dt = 1.0 / sample_hz
    vals: List[float] = []
    for _ in range(n):
        st = engine.get_stats()
        v = float(st.vrms_norm)
        if math.isfinite(v) and v > 0.0:
            vals.append(v)
        time.sleep(dt)

    if not vals:
        return float("nan"), float("nan")

    arr = np.array(vals, dtype=np.float64)
    return float(np.mean(arr)), float(np.std(arr))


def _prompt_and_capture_point(stdscr, engine: AudioEngine, default_db: str, title_prefix: str) -> Tuple[Optional[float], Optional[float], str]:
    ref = prompt_line(
        stdscr,
        f"{title_prefix} Enter reference dB (e.g., 94 or 114). Apply tone and hold steady. Esc=Cancel",
        default_db,
        secret=False,
    )
    if ref is None:
        return None, None, "cancel"
    try:
        ref_db = float(ref.strip())
    except Exception:
        return None, None, "bad_ref"

    curses.curs_set(0)
    stdscr.nodelay(False)
    stdscr.timeout(-1)
    stdscr.erase()
    stdscr.addstr(0, 0, f"{title_prefix} Ready to capture VRMS @ {ref_db:g} dB")
    stdscr.addstr(2, 0, "Keep it steady. Capture takes ~2 seconds.")
    stdscr.addstr(4, 0, "Press any key to start capture, Esc to cancel.")
    stdscr.refresh()
    ch = stdscr.getch()
    if ch == 27:
        stdscr.nodelay(True)
        stdscr.timeout(int(1000 / UI_REFRESH_HZ))
        return None, None, "cancel"

    stdscr.erase()
    stdscr.addstr(0, 0, f"{title_prefix} Capturing now… ({ref_db:g} dB)")
    stdscr.refresh()
    vavg, vstd = capture_vrms_avg(engine, seconds=2.0, sample_hz=20.0)

    stdscr.erase()
    stdscr.addstr(0, 0, f"Captured vrms_norm avg={vavg:.6f}, std={vstd:.6f}")
    stdscr.addstr(2, 0, "Press Enter to accept, Esc to cancel.")
    stdscr.refresh()
    while True:
        ch2 = stdscr.getch()
        if ch2 == 27:
            stdscr.nodelay(True)
            stdscr.timeout(int(1000 / UI_REFRESH_HZ))
            return None, None, "cancel"
        if ch2 in (10, 13, curses.KEY_ENTER):
            stdscr.nodelay(True)
            stdscr.timeout(int(1000 / UI_REFRESH_HZ))
            break

    if not (math.isfinite(vavg) and vavg > 0.0):
        return None, None, "bad_vrms"
    return ref_db, vavg, "ok"


def wizard_meter_linear(stdscr, engine: AudioEngine, cfg: dict) -> Tuple[bool, str]:
    """
    Calibrate meter_linear: db_meter = a*Vrms + b
    Prefer 2-point (94/114) for best slope stability.
    """
    pkey = engine.profile_key
    prof = cfg["profiles"].setdefault(pkey, {})
    prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
    prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})

    mode = prompt_line(
        stdscr,
        "Meter Linear Wizard — enter '1' (one-point, b=0) or '2' (two-point, recommended). Esc=Cancel",
        "2",
        secret=False,
    )
    if mode is None:
        return True, "Meter wizard cancelled."
    mode = mode.strip()
    if mode not in ("1", "2"):
        return False, "Invalid mode. Use 1 or 2."

    if mode == "1":
        d1, v1, s1 = _prompt_and_capture_point(stdscr, engine, "94", "[Meter]")
        if s1 != "ok":
            return (True, "Meter wizard cancelled.") if s1 == "cancel" else (False, f"Meter wizard failed ({s1}).")
        # one-point: assume b=0 (simple)
        a = float(d1 / v1)
        b = 0.0
    else:
        d1, v1, s1 = _prompt_and_capture_point(stdscr, engine, "94", "[Meter]")
        if s1 != "ok":
            return (True, "Meter wizard cancelled.") if s1 == "cancel" else (False, f"Meter wizard failed at point 1 ({s1}).")
        d2, v2, s2 = _prompt_and_capture_point(stdscr, engine, "114", "[Meter]")
        if s2 != "ok":
            return (True, "Meter wizard cancelled.") if s2 == "cancel" else (False, f"Meter wizard failed at point 2 ({s2}).")
        if abs(v2 - v1) < 1e-12:
            return False, "Meter wizard failed: Vrms points identical."
        a = float((d2 - d1) / (v2 - v1))
        b = float(d1 - a * v1)

    prof["meter_linear"]["a"] = a
    prof["meter_linear"]["b"] = b

    # apply live (keep energy params)
    el = prof["energy_log"]
    engine.set_profile(pkey, a, b, float(el.get("A", 0.0)), float(el.get("B", 0.0)))

    return True, f"Meter linear set ({pkey}): a={a:.6g}, b={b:.6g}  (press S to save)"


def wizard_energy_log(stdscr, engine: AudioEngine, cfg: dict) -> Tuple[bool, str]:
    """
    Calibrate energy_log: db_energy = A*log10(Vrms) + B
    1-point: A defaults to 20.0, solve B
    2-point: solve both A and B
    """
    pkey = engine.profile_key
    prof = cfg["profiles"].setdefault(pkey, {})
    prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
    prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})

    mode = prompt_line(
        stdscr,
        "Energy Log Wizard — enter '1' (one-point, A=20) or '2' (two-point solve A/B). Esc=Cancel",
        "1",
        secret=False,
    )
    if mode is None:
        return True, "Energy wizard cancelled."
    mode = mode.strip()
    if mode not in ("1", "2"):
        return False, "Invalid mode. Use 1 or 2."

    if mode == "1":
        d1, v1, s1 = _prompt_and_capture_point(stdscr, engine, "94", "[Energy]")
        if s1 != "ok":
            return (True, "Energy wizard cancelled.") if s1 == "cancel" else (False, f"Energy wizard failed ({s1}).")
        A = 20.0
        B = float(d1 - A * math.log10(v1))
    else:
        d1, v1, s1 = _prompt_and_capture_point(stdscr, engine, "94", "[Energy]")
        if s1 != "ok":
            return (True, "Energy wizard cancelled.") if s1 == "cancel" else (False, f"Energy wizard failed at point 1 ({s1}).")
        d2, v2, s2 = _prompt_and_capture_point(stdscr, engine, "114", "[Energy]")
        if s2 != "ok":
            return (True, "Energy wizard cancelled.") if s2 == "cancel" else (False, f"Energy wizard failed at point 2 ({s2}).")
        lv1 = math.log10(v1)
        lv2 = math.log10(v2)
        if abs(lv2 - lv1) < 1e-12:
            return False, "Energy wizard failed: log10(Vrms) points identical."
        A = float((d2 - d1) / (lv2 - lv1))
        B = float(d1 - A * lv1)

    prof["energy_log"]["A"] = A
    prof["energy_log"]["B"] = B

    # apply live (keep meter params)
    ml = prof["meter_linear"]
    engine.set_profile(pkey, float(ml.get("a", 0.0)), float(ml.get("b", 0.0)), A, B)

    return True, f"Energy log set ({pkey}): A={A:.6g}, B={B:.6g}  (press S to save)"


# -----------------------------
# Main TUI
# -----------------------------

def tui_main(stdscr, cfg: dict):
    curses.curs_set(0)
    stdscr.nodelay(True)
    stdscr.timeout(int(1000 / UI_REFRESH_HZ))

    audio_cfg = cfg["audio"]
    prof_cfg = cfg["profiles"]
    infl_cfg = cfg["influx"]

    samplerate = int(audio_cfg.get("samplerate", DEFAULT_SAMPLE_RATE))
    window_sec = float(audio_cfg.get("window_sec", DEFAULT_WINDOW_SEC))
    emit_sec = float(audio_cfg.get("emit_sec", DEFAULT_EMIT_SEC))

    engine = AudioEngine(samplerate=samplerate, window_sec=window_sec)

    # initial profile
    profile_key = audio_cfg.get("profile", "LINE")
    profile_key = "LINE" if profile_key not in ("MIC", "LINE") else profile_key
    prof = prof_cfg.get(profile_key, {})
    prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
    prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})

    ml = prof["meter_linear"]
    el = prof["energy_log"]
    engine.set_profile(profile_key, float(ml.get("a", 0.0)), float(ml.get("b", 0.0)), float(el.get("A", 0.0)), float(el.get("B", 0.0)))

    # initial device
    inputs = list_input_devices()
    device_index = audio_cfg.get("device_index", None)
    if device_index is None and inputs:
        device_index = inputs[0][0]

    engine.start(device_index=device_index)

    influx_enabled = bool(infl_cfg.get("enabled", False))
    last_emit = 0.0
    last_influx_msg = "disabled"

    overlay = ""
    overlay_until = 0.0

    help_lines = [
        "Keys: [M]=Mic  [L]=Line  [D]=Device menu  [↑/↓]=cycle dev  [I]=Toggle Influx  [E]=Edit Influx",
        "      [K]=Edit Cal  [C]=Meter Wizard  [G]=Energy Wizard  [X]=Clear Both  [S]=Save cfg  [Q]=Quit",
    ]

    def pick_device_menu() -> Optional[int]:
        nonlocal inputs
        inputs = list_input_devices()
        if not inputs:
            return None
        idx = 0
        while True:
            stdscr.erase()
            h, w = stdscr.getmaxyx()
            stdscr.addstr(0, 0, "Select Input Device (Enter=select, Esc=cancel)")
            for i, (di, name) in enumerate(inputs[: h - 2]):
                mark = "-> " if i == idx else "   "
                stdscr.addstr(i + 1, 0, (mark + f"[{di}] {name}")[: max(0, w - 1)])
            stdscr.refresh()

            ch = stdscr.getch()
            if ch == 27:
                return None
            if ch in (curses.KEY_UP, ord("k")):
                idx = max(0, idx - 1)
            elif ch in (curses.KEY_DOWN, ord("j")):
                idx = min(len(inputs) - 1, idx + 1)
            elif ch in (10, 13, curses.KEY_ENTER):
                return inputs[idx][0]

    def set_overlay(msg: str, sec: float = 2.0):
        nonlocal overlay, overlay_until
        overlay = msg
        overlay_until = time.time() + sec

    def apply_profile(pkey: str):
        nonlocal profile_key
        profile_key = pkey
        audio_cfg["profile"] = pkey
        prof = prof_cfg.setdefault(pkey, {})
        prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
        prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})
        ml = prof["meter_linear"]
        el = prof["energy_log"]
        engine.set_profile(pkey, float(ml.get("a", 0.0)), float(ml.get("b", 0.0)), float(el.get("A", 0.0)), float(el.get("B", 0.0)))

    def draw():
        stdscr.erase()
        h, w = stdscr.getmaxyx()
        s = engine.get_stats()

        stdscr.addstr(0, 0, "SPL TUI Logger — Dual Model: Meter (linear) + Energy (log)"[: max(0, w - 1)])

        mv = "VALID" if s.db_meter_valid else "INVALID"
        ev = "VALID" if s.db_energy_valid else "INVALID"
        stdscr.addstr(2, 0, f"Profile: {engine.profile_key}   Device: {device_index}  {s.device_name}"[: max(0, w - 1)])
        stdscr.addstr(3, 0, f"SampleRate: {samplerate} Hz   Window: {window_sec:.2f}s   Emit: {emit_sec:.2f}s"[: max(0, w - 1)])

        if s.db_meter_valid and math.isfinite(s.db_meter):
            meter_str = f"{s.db_meter:.2f} dB"
        else:
            meter_str = "N/A (uncalibrated)"
        if s.db_energy_valid and math.isfinite(s.db_energy):
            energy_str = f"{s.db_energy:.2f} dB"
        else:
            energy_str = "N/A (uncalibrated)"

        stdscr.addstr(5, 0, f"Meter SPL (linear)   [{mv}]: {meter_str}"[: max(0, w - 1)])
        stdscr.addstr(6, 0, f"Energy Index (log)   [{ev}]: {energy_str}"[: max(0, w - 1)])

        clip_str = "YES" if s.clipped else "no"
        stdscr.addstr(8, 0, f"Vrms_norm: {s.vrms_norm:.6f}    Peak: {s.peak:.3f}    CLIP: {clip_str}"[: max(0, w - 1)])
        stdscr.addstr(9, 0, f"Last audio update (UTC): {s.last_update_utc}"[: max(0, w - 1)])

        infl = "ON" if influx_enabled else "OFF"
        stdscr.addstr(11, 0, f"InfluxDB: {infl}  last={last_influx_msg}"[: max(0, w - 1)])
        stdscr.addstr(12, 0, f"Influx target: {infl_cfg.get('url','')}  org={infl_cfg.get('org','')}  bucket={infl_cfg.get('bucket','')}"[: max(0, w - 1)])

        if engine.last_error:
            stdscr.addstr(14, 0, f"Audio status: {engine.last_error}"[: max(0, w - 1)])
        else:
            stdscr.addstr(14, 0, "Audio status: ok"[: max(0, w - 1)])

        stdscr.addstr(16, 0, PROFILE_NOTES.get(engine.profile_key, "")[: max(0, w - 1)])

        y = max(18, h - len(help_lines) - 2)
        for i, line in enumerate(help_lines):
            if y + i < h:
                stdscr.addstr(y + i, 0, line[: max(0, w - 1)])

        if overlay and time.time() < overlay_until and h > 0:
            stdscr.addstr(h - 1, 0, overlay[: max(0, w - 1)])

        stdscr.refresh()

    while True:
        now = time.time()

        if influx_enabled and (now - last_emit) >= emit_sec:
            st = engine.get_stats()

            tags = dict(infl_cfg.get("tags", {}))
            tags["profile"] = engine.profile_key
            tags["cal_model"] = "dual"

            fields: Dict[str, object] = {
                "vrms_norm": float(st.vrms_norm) if math.isfinite(st.vrms_norm) else float("nan"),
                "peak": float(st.peak) if math.isfinite(st.peak) else float("nan"),
                "clipped": int(st.clipped),

                "db_meter_valid": int(st.db_meter_valid),
                "db_energy_valid": int(st.db_energy_valid),
            }
            if st.db_meter_valid and math.isfinite(st.db_meter):
                fields["db_meter"] = float(st.db_meter)
            if st.db_energy_valid and math.isfinite(st.db_energy):
                fields["db_energy"] = float(st.db_energy)

            line = to_influx_line(infl_cfg.get("measurement", "sound_level"), tags, fields, now_ns())
            ok, msg = influx_write(
                infl_cfg.get("url", ""),
                infl_cfg.get("org", ""),
                infl_cfg.get("bucket", ""),
                infl_cfg.get("token", ""),
                line,
            )
            last_influx_msg = msg if ok else ("ERR: " + msg)
            last_emit = now

        draw()

        ch = stdscr.getch()
        if ch == -1:
            continue

        if ch in (ord("q"), ord("Q")):
            break

        if ch in (ord("m"), ord("M")):
            apply_profile("MIC")
            set_overlay("Switched profile -> MIC", 1.5)

        if ch in (ord("l"), ord("L")):
            apply_profile("LINE")
            set_overlay("Switched profile -> LINE", 1.5)

        if ch in (ord("i"), ord("I")):
            influx_enabled = not influx_enabled
            infl_cfg["enabled"] = influx_enabled
            set_overlay(f"Influx toggled: {'ON' if influx_enabled else 'OFF'}", 1.5)

        if ch in (ord("d"), ord("D")):
            new_dev = pick_device_menu()
            if new_dev is not None:
                device_index = new_dev
                audio_cfg["device_index"] = device_index
                engine.start(device_index=device_index)
                set_overlay(f"Switched device -> {device_index}", 1.5)

        if ch == curses.KEY_UP:
            inputs = list_input_devices()
            idxs = [di for di, _ in inputs]
            if idxs:
                if device_index in idxs:
                    k = max(0, idxs.index(device_index) - 1)
                    device_index = idxs[k]
                else:
                    device_index = idxs[0]
                audio_cfg["device_index"] = device_index
                engine.start(device_index=device_index)
                set_overlay(f"Device -> {device_index}", 1.0)

        if ch == curses.KEY_DOWN:
            inputs = list_input_devices()
            idxs = [di for di, _ in inputs]
            if idxs:
                if device_index in idxs:
                    k = min(len(idxs) - 1, idxs.index(device_index) + 1)
                    device_index = idxs[k]
                else:
                    device_index = idxs[0]
                audio_cfg["device_index"] = device_index
                engine.start(device_index=device_index)
                set_overlay(f"Device -> {device_index}", 1.0)

        if ch in (ord("e"), ord("E")):
            ok, msg = edit_influx_menu(stdscr, cfg)
            set_overlay(msg, 2.0)
            infl_cfg = cfg["influx"]
            influx_enabled = bool(infl_cfg.get("enabled", False))

        if ch in (ord("k"), ord("K")):
            ok, msg = edit_calibration_menu(stdscr, cfg, engine.profile_key)
            set_overlay(msg, 2.0)
            # reload calibration into engine
            prof = prof_cfg.setdefault(engine.profile_key, {})
            prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
            prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})
            ml = prof["meter_linear"]
            el = prof["energy_log"]
            engine.set_profile(engine.profile_key, float(ml.get("a", 0.0)), float(ml.get("b", 0.0)), float(el.get("A", 0.0)), float(el.get("B", 0.0)))

        if ch in (ord("c"), ord("C")):
            ok, msg = wizard_meter_linear(stdscr, engine, cfg)
            set_overlay(msg, 3.0)

        if ch in (ord("g"), ord("G")):
            ok, msg = wizard_energy_log(stdscr, engine, cfg)
            set_overlay(msg, 3.0)

        if ch in (ord("x"), ord("X")):
            # clear in config for current profile
            prof = prof_cfg.setdefault(engine.profile_key, {})
            prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
            prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})
            prof["meter_linear"]["a"] = 0.0
            prof["meter_linear"]["b"] = 0.0
            prof["energy_log"]["A"] = 0.0
            prof["energy_log"]["B"] = 0.0

            engine.clear_calibration()
            set_overlay(f"Cleared BOTH calibrations for {engine.profile_key}. Press S to save.", 2.5)

        if ch in (ord("s"), ord("S")):
            ok, msg = save_config(cfg)
            set_overlay(msg, 2.0)

    engine.stop()


def migrate_old_config(cfg: dict) -> dict:
    """
    Backward compatibility:
    - If old config used profiles.<P>.cal_a / cal_b (linear), migrate to meter_linear.a/b
    - If old config used profiles.<P>.cal_A / cal_B (log-only), migrate to energy_log.A/B
    """
    profiles = cfg.get("profiles", {})
    for pkey in ("MIC", "LINE"):
        prof = profiles.get(pkey, {})
        if not isinstance(prof, dict):
            continue

        # Ensure new structure exists
        prof.setdefault("meter_linear", {"a": 0.0, "b": 0.0})
        prof.setdefault("energy_log", {"A": 0.0, "B": 0.0})

        # migrate cal_a/cal_b -> meter_linear
        if "cal_a" in prof or "cal_b" in prof:
            try:
                prof["meter_linear"]["a"] = float(prof.get("cal_a", 0.0))
                prof["meter_linear"]["b"] = float(prof.get("cal_b", 0.0))
            except Exception:
                pass
            prof.pop("cal_a", None)
            prof.pop("cal_b", None)

        # migrate cal_A/cal_B -> energy_log (if existed in some older variant)
        if "cal_A" in prof or "cal_B" in prof:
            try:
                prof["energy_log"]["A"] = float(prof.get("cal_A", 0.0))
                prof["energy_log"]["B"] = float(prof.get("cal_B", 0.0))
            except Exception:
                pass
            prof.pop("cal_A", None)
            prof.pop("cal_B", None)

        profiles[pkey] = prof

    cfg["profiles"] = profiles
    return cfg


def main():
    disk = load_config()
    cfg = deep_merge(DEFAULT_CFG, disk)
    cfg = migrate_old_config(cfg)
    curses.wrapper(tui_main, cfg)


if __name__ == "__main__":
    main()

