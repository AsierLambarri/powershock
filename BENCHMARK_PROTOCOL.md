# Baseline Benchmark Protocol (3× 30-Minute YouTube Runs)

This protocol produces clean, comparable measurements across **30%**, **65%**, and **100%** display brightness — isolating the exact display backlight Watt curve as well as CPU, iGPU/Media Engine (`gt0`/`gt1`), C-state, and rest-of-system power draw.

---

## Pre-Run Checklist (Keep Identical Across All 3 Runs)

1. **Unplug AC power** before starting (`powermon.py` checks `AC0/online` and warns if plugged in).
2. **Start at similar battery state** (ideally > 50% so battery voltage stays near the flat region, though `powermon.py` measures true `V × A` and Coulomb-integrated Wh either way).
3. **Same browser & video:**
   - Open the **same YouTube video** (pick a ≥35 min video, e.g., a 1080p60 nature/documentary or looping 4K/1080p stream), set a **fixed quality** (don't leave on *Auto* — e.g., lock to **1080p60**), and use the **same window state** (e.g., fullscreen or maximized) across all three runs.
   - Note the video codec from YouTube's **Right-click → Stats for nerds** (e.g. `av01` AV1 vs `vp09` VP9 vs `avc1` H.264) and pass it in `--notes`.
4. **Same audio & radios:**
   - Same speaker volume (or muted/headphones) across all 3 runs.
   - Same Wi-Fi network, Bluetooth OFF (or identical state), keyboard backlight OFF.
   - Close unnecessary background apps / heavy browser tabs so noise stays minimal.
5. **Same refresh rate & KDE power profile:**
   - Record your current refresh rate (`60 Hz` or `120 Hz`) and KDE power profile (e.g., *Power Saver* or *Balanced*) — keep identical across the 3 baseline runs.
6. **Set exact brightness** before each run (`30%`, `65%`, `100%`) and disable screen auto-dim / sleep during the 30-minute playback (YouTube fullscreen normally inhibits idle sleep, or click *Manually block sleep and screen locking* in KDE's Battery applet).

---

## Step 0 — Calibrate Monitor Self-Overhead (Observer Effect)

Before (or alongside) the 30-minute runs, measure how much power `powermon.py` itself draws on your machine (polling rate + `/proc` scan + `turbostat` + live terminal redraws). Leave the laptop **idle on battery** (untouched, same 30% brightness):

```bash
# Quick (~7 min) or full (~17 min, omit --quick) ABBA self-calibration
sudo python3 ~/powershock/tools/calibrate.py --quick
```

This writes `~/powershock/logs/<timestamp>_calibration/calibration.json` + `calibration.md`, giving:
- Exact **mJ/sample** and constant resident overhead ($P_{\text{const}} + E_{\text{sample}} \cdot f$),
- Exact **mW cost** of live terminal printing (`full_tty` vs `--quiet`), `--no-procs`, `--no-turbostat`, and `--minimal`,
- Bias-correction parameters for `analyze.py --calibration`.

*(Tip: Passing `--quiet` to `powermon.py` during your 30-minute runs avoids waking Konsole/KWin/PSR every 2 seconds.)*

---

## Running the 3 Baseline Tests

Run each test with `sudo` so `powermon.py` captures **Intel RAPL domain watts**, **`turbostat` Package C-states (`PC2–PC10`)**, **`i915` Panel Self Refresh (PSR)**, and **`lspci` ASPM link states**:

### Run 1 — 30% Brightness (30 min)
```bash
sudo python3 ~/powershock/tools/powermon.py \
  --label baseline-yt-30pct \
  --duration 30m \
  --interval 2 \
  --quiet \
  --notes "Stock Fedora 45, 30% brightness, 1080p60 YouTube (codec: ...)"
```

### Run 2 — 65% Brightness (30 min)
```bash
sudo python3 ~/powershock/tools/powermon.py \
  --label baseline-yt-65pct \
  --duration 30m \
  --interval 2 \
  --quiet \
  --notes "Stock Fedora 45, 65% brightness, 1080p60 YouTube (codec: ...)"
```

### Run 3 — 100% Brightness (30 min)
```bash
sudo python3 ~/powershock/tools/powermon.py \
  --label baseline-yt-100pct \
  --duration 30m \
  --interval 2 \
  --quiet \
  --notes "Stock Fedora 45, 100% brightness, 1080p60 YouTube (codec: ...)"
```

*(Tip: Do a quick 30-second test run first with `--label smoke-test --duration 30s` to verify `sudo`, `turbostat`, `BAT0`, and `PSR` all show clean values before committing to the 30-minute runs.)*

---

## Output Files Generated Per Run

Each run writes a self-contained timestamped directory under `~/powershock/logs/<timestamp>_<label>/`:

| File | Contents |
| --- | --- |
| `snapshot_start.json` | Complete hardware, OS, `tuned`, `qc71_laptop`, EDID, display mode, `vainfo`, CPU topology, PCIe ASPM/PM, USB PM, Wi-Fi/audio, and battery snapshot at start |
| `snapshot_end.json` | Matching snapshot at end (catches any drift in brightness, profile, charge, or state) |
| `samples.jsonl` | Full nested per-sample telemetry (every 2s): battery, RAPL, `turbostat` C-states, per-cluster P/E/LP-E CPU freq & busy %, `gt0`/`gt1` GPU/media freq & RC6 %, PSR, temps, fans, NVMe, Wi-Fi/Eth, audio, PCIe/USB PM, top processes & wakeups, top IRQs |
| `metrics.csv` | Flat time-series table (~75 columns) ready for plotting or spreadsheets |
| `summary.json` | Aggregated statistics (`mean`, `median`, `p10`, `p90`, `min`, `max`), Coulomb-verified Wh, projected runtime, top run-wide processes & IRQs, and automated red-flag diagnostics |
| `summary.md` | Human-readable Markdown report of the run |

---

## Analyzing & Comparing Runs

Compare all three runs side-by-side (also computes the exact **display backlight Watt slope** from `Rest-of-System W` across brightness levels!):

```bash
python3 ~/powershock/tools/analyze.py ~/powershock/logs/*baseline-yt-* \
  --calibration ~/powershock/logs/*_calibration/calibration.json
```

Export a Markdown comparison report:

```bash
python3 ~/powershock/tools/analyze.py ~/powershock/logs/*baseline-yt-* \
  --calibration ~/powershock/logs/*_calibration/calibration.json \
  --markdown > ~/powershock/BASELINE_RESULTS.md
```
