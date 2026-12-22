# powershock

> Measure-first Linux power telemetry and battery-life tuning for modern Intel laptops — built on a **Slimbook Executive 14 (UC2 · Core Ultra 7 255H · 99.1 Wh)** running **Fedora KDE Plasma**.

*(Companion repo to [`bioshock`](../bioshock): `bioshock` handles the portable user-space KDE Plasma 6 desktop; `powershock` handles hardware-level power telemetry, benchmarking, and reversible power optimization.)*

## Why

Modern H-series laptops pack massive batteries (99 Wh) and efficient 3nm silicon, yet out of the box on Linux they often draw **10–14 W** in light use due to silent power leaks — un-suspended PCIe controllers blocking deep C-states (`PC8`/`PC10`), high-refresh 2.8K panels, disconnected EC/TDP profiles, or CPU-decoded video.

**`powershock` follows a strict rule: measure first, tune second.**

1. **Attribute every Watt** using a low-overhead, strictly read-only telemetry logger (`tools/powermon.py`) that separates total battery draw into **Intel RAPL Package** (`Core` + `iGPU` + `SoC`) vs. **Rest-of-System** (screen backlight, panel, RAM, NVMe, Wi-Fi, Ethernet/PCIe, fans).
2. **Pinpoint real leaks** across Package C-states (`PC2–PC10`), Arrow Lake P/E/LP-E core clusters, `gt0`/`gt1` GPU & hardware video-decode sleep (`RC6`), Panel Self Refresh (`PSR`), PCIe runtime PM duty cycles, top processes, and hardware IRQs.
3. **Apply only verified, reversible tweaks** — bridging Fedora's `tuned` profiles with `qc71_laptop` EC/TDP limits, PCIe ASPM/runtime PM, Wi-Fi power saving, and AC/battery refresh-rate switching.

## Tools Included

### `tools/powermon.py` — Continuous Multi-Source Power Logger
Pure Python 3 standard library (zero external packages, strictly read-only).

| Subsystem | Metrics Logged |
| --- | --- |
| **Battery & Energy** | Instantaneous `V × A` discharge watts, Coulomb-integrated (`ΔmAh × V`) & trapezoidal Wh, projected full-charge runtime |
| **Intel RAPL & Split** *(root)* | `package`, `core`, `uncore`, `psys` watts + derived **`Rest-of-System = Battery W − RAPL Package W`** |
| **CPU & C-States** | `turbostat` `PC2`–`PC10` & core C-states *(root)*, plus per-cluster busy % and MHz for **P-cores**, **E-cores**, and **LP E-cores** |
| **GPU, Video & Display** | `gt0` (Render) & `gt1` (Media/HW decode) MHz + `RC6` sleep %, `i915` PSR sleep % *(root)*, KDE active mode, live backlight % |
| **Thermals, I/O & Radios** | `qc71_laptop` fan RPM/PWM, CPU/EC/NVMe/RAM/Wi-Fi temps, NVMe throughput/IOPS, Wi-Fi/Eth traffic, audio streams |
| **Blame Attribution** | PCIe & USB runtime PM active duty cycles (Ethernet, SD reader, NVMe, Wi-Fi, GPU, Audio), top CPU processes, wakeups, and hardware IRQs |

Each run creates a timestamped folder under `logs/` containing `snapshot_start.json`, `snapshot_end.json`, `samples.jsonl`, `metrics.csv`, `summary.json`, and a human-readable `summary.md`.

### `tools/calibrate.py` — Self-Bootstrapping Observer-Effect Calibrator
Measures how much power, CPU, and display/PSR wakefulness `powermon.py` itself consumes by running interleaved (ABBA) rounds against zero-observer sleep anchors (`anchor_sleep`, `anchor_bat_10s`):
- **Sampling-rate sweep** (`5s`, `2s`, `1s`, `0.5s`) fits $\Delta P(f) = P_{\text{const}} + E_{\text{sample}} \cdot f$ (exact mJ/sample + constant resident overhead + bootstrap 95% CIs).
- **Collector ablation sweep** isolates the exact mW cost of live terminal printing vs. `--quiet` (Konsole redraws / PSR breaks), `--no-procs` (`/proc/<pid>` scanning), `--no-turbostat`, and `--minimal`.

### `tools/analyze.py` — Multi-Run Comparator & Backlight Curve Fitter
Compares two or more runs side-by-side in Markdown, fits the display's exact **Watt-per-brightness slope** (`W per +10%` and `0%→100%` swing), and optionally accepts `--calibration <calibration.json>` to subtract measured monitor overhead.

## Quickstart

Run with `sudo` to unlock Intel RAPL watts, `turbostat` Package C-states, `i915` PSR status, and `lspci` ASPM details (running without `sudo` still works and gracefully logs all unprivileged `sysfs`/`procfs` metrics):

```bash
# 1. Calibrate monitor self-overhead first (idle desktop on battery, ~7 min quick mode)
sudo python3 ~/powershock/tools/calibrate.py --quick

# 2. 30-minute baseline test at 30% brightness (--quiet avoids terminal redraws)
sudo python3 ~/powershock/tools/powermon.py \
  --label baseline-yt-30pct \
  --duration 30m \
  --interval 2 \
  --quiet \
  --notes "Stock Fedora 45, 30% brightness, YouTube 1080p60"

# 3. Compare runs side-by-side (with optional observer-overhead correction)
python3 ~/powershock/tools/analyze.py ~/powershock/logs/*baseline-yt-* \
  --calibration ~/powershock/logs/*_calibration/calibration.json
```

## Documentation

- [`POWER_NOTES.md`](POWER_NOTES.md) — Hardware audit (Slimbook Executive 14 UC2 vs. LG Gram 13Z990, panel EDID, `tuned`/`qc71_laptop` EC state, VA-API codecs, suspected PCIe/Wi-Fi leaks).
- [`BENCHMARK_PROTOCOL.md`](BENCHMARK_PROTOCOL.md) — Controlled 3×30-minute YouTube playback test protocol (30% / 65% / 100% brightness).

## Repository Layout

```text
powershock/
├── README.md
├── POWER_NOTES.md            # Hardware audit & tuning hypotheses
├── BENCHMARK_PROTOCOL.md     # Controlled brightness/workload test protocol
├── tools/
│   ├── powermon.py           # Read-only continuous power telemetry logger
│   ├── calibrate.py          # Self-bootstrapping observer-effect calibrator
│   └── analyze.py            # Multi-run comparator, backlight curve & bias correction
└── logs/                     # Local telemetry outputs (gitignored)
```

*(System tuning profiles & opt-in scripts will be added only after baseline runs are complete.)*

## Roadmap

- [x] Hardware & power-leak audit ([`POWER_NOTES.md`](POWER_NOTES.md))
- [x] Continuous multi-source telemetry logger (`tools/powermon.py`)
- [x] Self-bootstrapping observer-effect calibrator (`tools/calibrate.py`)
- [x] Multi-run analyzer, backlight curve estimator & bias correction (`tools/analyze.py`)
- [ ] Baseline measurements (3× 30 min YouTube @ 30% / 65% / 100% brightness)
- [ ] Baseline report & Watt attribution breakdown
- [ ] Modular, reversible tuning (`tuned` custom battery profile, `qc71_laptop` EC/TDP rules, PCIe/Wi-Fi PM, AC/battery Hz hooks)
- [ ] Post-tuning verification runs (identical protocol)
