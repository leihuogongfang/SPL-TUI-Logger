# SPL TUI PipeWire Logger (Dual-Model Calibration)

A terminal (TUI) sound level logger for Linux that reads an **audio Line-in/Mic** via **PipeWire/ALSA** and outputs **two dB-like values at the same time**:

- **Meter SPL (Linear / Meter-Mapped)**: matches your physical sound level meter display (e.g., Extech 407730 AC output).
- **Energy Index (Log / Trend)**: a log-scaled indicator useful for trend analysis and event comparison.

This project is designed for **engineering telemetry**: stable, repeatable logging + optional InfluxDB/Grafana visualization.

---

## Why “Dual-Model”?

When you connect a **sound level meter’s analog output** (AC output) into a PC’s **true Line-in**, the PC is **not** measuring raw sound pressure. It is digitizing the meter’s processed output.

So we keep two honest worlds:

### 1) Meter SPL (Linear) — for matching the meter display
This is for “digitizing the meter”.

\[
db\_meter = a \cdot Vrms + b
\]

Calibrate using **two points** (recommended): **94 dB / 114 dB @ 1 kHz**.

### 2) Energy Index (Log) — for trend / comparison
This is for “log-shaped energy behavior” and comparisons over time.

\[
db\_energy = A \cdot \log_{10}(Vrms) + B
\]

You can do **1-point** (default \(A=20\)) or **2-point** calibration.

> Important: `db_energy` is *not guaranteed* to match your meter display. It is a separate “trend axis”.

---

## Features

- ✅ Curses-based TUI
- ✅ PipeWire/ALSA capture via `sounddevice`
- ✅ True **Line-in** friendly (recommended)
- ✅ Two outputs simultaneously:
  - `db_meter` (linear, meter-mapped)
  - `db_energy` (log, trend)
- ✅ Stores config & calibrations per profile: `MIC` / `LINE`
- ✅ Optional InfluxDB v2 logging (fields include both models)
- ✅ Calibration wizards:
  - `C` = Meter Linear Wizard (94/114)
  - `G` = Energy Log Wizard (1-point or 2-point)

---

## Requirements

- Linux with PipeWire (or ALSA)
- Python 3.9+ recommended
- System packages (examples):
  - `pipewire`, `wireplumber` (if you use PipeWire)
  - audio input device with **true Line-in** (recommended)

Python packages:
- `numpy`
- `sounddevice`
- `requests` (only needed if InfluxDB write is enabled)

---

## Install

### 1) Create a venv

```bash
python3 -m venv .venv
source .venv/bin/activate
```

### 2) Install dependencies

```bash
pip install numpy sounddevice requests
```

> If `sounddevice` fails to work, you may need PortAudio:
>
> - Fedora: `sudo dnf install portaudio portaudio-devel`
> - Ubuntu/Debian: `sudo apt-get install libportaudio2 portaudio19-dev`

---

## Run

```bash
python3 spl_tui_pipewire.py
```

Config is stored at:

```text
~/.config/spl_tui_pipewire/config.json
```

---

## Key Controls (TUI)

- `L` : switch to **LINE** profile (recommended)
- `M` : switch to MIC profile
- `D` : device menu
- `↑ / ↓` : cycle input devices
- `C` : **Meter Linear calibration wizard** (recommended 2-point 94/114)
- `G` : **Energy Log calibration wizard** (1-point or 2-point)
- `K` : edit both calibrations manually (advanced)
- `X` : clear BOTH calibrations for current profile
- `I` : toggle InfluxDB on/off
- `E` : edit InfluxDB config
- `S` : save config
- `Q` : quit

---

## Calibration Workflow (Recommended)

### A) Meter SPL (Linear) — match your physical meter display

1. Press `L` to use LINE profile.
2. Press `C`
3. Choose `2` (two-point)
4. Apply 1 kHz calibrator at **94 dB**, capture
5. Apply 1 kHz calibrator at **114 dB**, capture
6. Press `S` to save.

This produces `a` and `b` in:

```json
profiles.LINE.meter_linear
```

### B) Energy Index (Log) — trend axis

1. Press `G`
2. Choose `1` (one-point) to keep `A = 20.0`
3. Apply 94 dB tone and capture (solves `B`)
4. Press `S` to save.

This produces `A` and `B` in:

```json
profiles.LINE.energy_log
```

---

## InfluxDB v2 Logging

Enable InfluxDB logging in the TUI:
- Press `I` to toggle enabled
- Press `E` to edit connection settings:
  - URL, org, bucket, token, measurement, tags

### What gets written

**Measurement:** `sound_level` (default)

**Tags:**
- `profile=LINE|MIC`
- `cal_model=dual`
- plus your configured tags (site/room/weighting/response/etc)

**Fields:**
- `vrms_norm` (float)
- `peak` (float)
- `clipped` (int)
- `db_meter_valid` (int)
- `db_energy_valid` (int)
- `db_meter` (float, only if valid)
- `db_energy` (float, only if valid)

---

## DSP / “Modern Audio” Notes

For measurement work, you want **no AGC / noise suppression / echo cancellation**.

If you’re on true Line-in and your `pw-top` does NOT show modules like:
- `echo-cancel`
- `noise-suppress`
- `filter-chain`

…you are usually clean.

If you suspect DSP is still enabled, consider creating a WirePlumber override that disables:
- auto-gain-control
- noise-suppression
- echo-cancel

(Exact method varies by distro/WirePlumber version.)

---

## Practical Guidance (Reality Check)

- This tool works best to:
  - log and compare noise levels over time
  - detect events / anomalies
  - build dashboards (InfluxDB + Grafana)

- If you require **precision absolute SPL** at low levels (e.g., < 50–60 dB),
  the limiting factor is often the **meter analog output behavior** + noise floor,
  not the computer.

That’s why we provide **both**:
- `db_meter` for matching the meter display
- `db_energy` for stable trend visualization

---

## License

MIT (or your preferred license)

---

## Credits

Built for practical engineering telemetry on Linux with PipeWire.

If you’re using an external sound level meter analog output (e.g., Extech 407730), keep:
- weighting (A/C)
- response (FAST/SLOW)
- gain
consistent between calibration and measurement.
