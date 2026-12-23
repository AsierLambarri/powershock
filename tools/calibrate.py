#!/usr/bin/env python3
"""
powershock / calibrate.py — Self-bootstrapping observer-effect calibrator for powermon.py.

Measures how much power, CPU, GPU/PSR wakefulness, and battery draw `powermon.py`
itself introduces, using three mutually reinforcing experimental methods:

  1. Zero-Observer Sleep Anchor (`anchor_sleep`):
     Reads hardware accumulators (Intel RAPL energy_uj, /proc/stat, GPU gt0/gt1 RC6,
     i915 PSR perf counter) ONCE before and ONCE after sleeping the full block
     (literally 0 wakeups during the block) to measure the true unperturbed baseline.

  2. Ultra-Light Wall-Power Anchor (`anchor_bat_10s`):
     Reads ONLY BAT0 voltage_now + current_now once every 10s (no /proc scan, no
     turbostat, no stdout, no disk writes) to establish a near-zero wall-power anchor
     capable of capturing display/PSR/motherboard observer effects beyond RAPL.

  3. Interleaved Frequency Sweep + Collector Ablation Sweep (ABBA order):
     Runs the real `powermon.py` subprocess across:
       - Sampling frequencies f = 1/T (5s -> 0.2Hz, 2s -> 0.5Hz, 1s -> 1.0Hz, 0.5s -> 2.0Hz)
         to decompose monitor overhead into:
             DeltaP(f) = P_const + E_sample * f
         (constant resident overhead P_const + marginal energy per sample E_sample in mJ)
       - Collector ablations at 2s: full_tty (live terminal print), full_quiet (--quiet),
         no_procs (--no-procs), no_turbostat (--no-turbostat), minimal (--minimal)
         to attribute exact mW cost to terminal redraws/PSR breaks, /proc scanning,
         and turbostat MSR polling.

     Rounds are reversed (ABBA) and bracketed by anchors to cancel thermal/battery drift,
     with non-parametric bootstrap confidence intervals over samples/blocks.

Outputs `logs/<timestamp>_calibration/calibration.json` + `calibration.md`, which can
be passed to `tools/analyze.py --calibration <calibration.json>` to bias-correct runs.

Run on a quiet, steady workload (ideally idle desktop on battery, untouched during run)
with `sudo` so RAPL & PSR hardware counters are available.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import math
import os
import pwd
import random
import re
import shutil
import signal
import statistics
import subprocess
import sys
import time
from collections import defaultdict
from pathlib import Path
from typing import Any

# Reuse clean discovery/read helpers directly from powermon.py without writing root-owned __pycache__
sys.dont_write_bytecode = True
TOOLS_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(TOOLS_DIR))
import powermon as pm  # noqa: E402


# ---------------------------------------------------------------------------
# Hardware accumulator snapshot for zero-observer bracketing
# ---------------------------------------------------------------------------

class BracketingCounters:
    def __init__(self) -> None:
        self.bat_path = pm.discover_battery()
        self.ac_path = pm.discover_ac()
        self.drm_name, self.drm_path = pm.discover_intel_drm_card()
        self.drm_idx = self.drm_name.replace("card", "") if self.drm_name else None
        self.bl_path = pm.discover_backlight()
        self.rapl_domains = pm.discover_rapl_domains()

    def read_point(self) -> dict[str, Any]:
        t_mono = time.monotonic()
        rapl: dict[str, int | None] = {}
        for d in self.rapl_domains:
            if d["readable"]:
                rapl[d["key"]] = pm.read_int(d["path"] / "energy_uj")
        proc_cpus, ctxt, intr, _ = pm.read_proc_stat()
        rc6: dict[str, int | None] = {}
        if self.drm_path:
            for gt in ("gt0", "gt1"):
                rc6[gt] = pm.read_int(self.drm_path / "gt" / gt / "rc6_residency_ms")
        psr = pm.read_i915_psr(self.drm_idx)
        bl_cur = pm.read_int(self.bl_path / "actual_brightness") if self.bl_path else None
        bl_max = pm.read_int(self.bl_path / "max_brightness") if self.bl_path else None
        return {
            "t_mono": t_mono,
            "rapl": rapl,
            "cpu_stat": proc_cpus.get("cpu"),
            "ctxt": ctxt,
            "intr": intr,
            "rc6": rc6,
            "psr_perf": psr.get("perf_counter") if psr else None,
            "ac_online": pm.read_int(self.ac_path / "online") if self.ac_path else None,
            "bat_status": pm.read_text(self.bat_path / "status") if self.bat_path else None,
            "bat_cap": pm.read_int(self.bat_path / "capacity") if self.bat_path else None,
            "backlight_pct": round(bl_cur * 100.0 / bl_max, 2) if (bl_cur is not None and bl_max) else None,
        }

    def read_bat_discharge_w(self) -> float | None:
        if not self.bat_path:
            return None
        status = pm.read_text(self.bat_path / "status")
        if status != "Discharging":
            return None
        p_uw = pm.read_int(self.bat_path / "power_now")
        if p_uw is not None:
            return abs(p_uw) / 1e6
        v_uv = pm.read_int(self.bat_path / "voltage_now")
        i_ua = pm.read_int(self.bat_path / "current_now")
        if v_uv is not None and i_ua is not None:
            return (v_uv / 1e6) * (abs(i_ua) / 1e6)
        return None

    def diff(self, p0: dict[str, Any], p1: dict[str, Any]) -> dict[str, Any]:
        dt_s = max(p1["t_mono"] - p0["t_mono"], 1e-6)
        out: dict[str, Any] = {
            "dt_s": round(dt_s, 3),
            "t_mid": round(0.5 * (p0["t_mono"] + p1["t_mono"]), 3),
            "ac_online": 1 if (p0["ac_online"] == 1 or p1["ac_online"] == 1) else 0,
            "backlight_pct": p1["backlight_pct"],
        }

        # RAPL domain watts
        for d in self.rapl_domains:
            k = d["key"]
            v0 = p0["rapl"].get(k)
            v1 = p1["rapl"].get(k)
            w_val = None
            if v0 is not None and v1 is not None:
                duj = v1 - v0
                if duj < 0:
                    duj += d["max_range_uj"]
                w = duj / (dt_s * 1e6)
                if 0.0 <= w <= 300.0:
                    w_val = round(w, 5)
            out[f"rapl_{k}_w"] = w_val

        # CPU %
        cpu_pct = None
        a, b = p0["cpu_stat"], p1["cpu_stat"]
        if a and b and len(a) >= 5 and len(b) >= 5:
            deltas = [max(0, y - x) for x, y in zip(a, b)]
            tot = sum(deltas)
            if tot > 0:
                cpu_pct = round((tot - (deltas[3] + deltas[4])) * 100.0 / tot, 3)
        out["cpu_busy_pct"] = cpu_pct
        out["ctxt_per_s"] = round(max(0, p1["ctxt"] - p0["ctxt"]) / dt_s, 1)
        out["intr_per_s"] = round(max(0, p1["intr"] - p0["intr"]) / dt_s, 1)

        # GPU RC6 %
        for gt in ("gt0", "gt1"):
            r0 = p0["rc6"].get(gt)
            r1 = p1["rc6"].get(gt)
            rc6_pct = None
            if r0 is not None and r1 is not None and r1 >= r0:
                rc6_pct = round(min(100.0, ((r1 - r0) / (dt_s * 1000.0)) * 100.0), 2)
            out[f"{gt}_rc6_pct"] = rc6_pct

        # PSR sleep %
        psr_pct = None
        if p0["psr_perf"] is not None and p1["psr_perf"] is not None and p1["psr_perf"] >= p0["psr_perf"]:
            psr_pct = round(min(100.0, ((p1["psr_perf"] - p0["psr_perf"]) / (dt_s * 1000.0)) * 100.0), 2)
        out["psr_sleep_pct"] = psr_pct

        return out


# ---------------------------------------------------------------------------
# Regression & statistical bootstrapping helpers
# ---------------------------------------------------------------------------

def ols_fit(xs: list[float], ys: list[float]) -> dict[str, float] | None:
    """Ordinary least squares y = intercept + slope * x with R^2."""
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    if sxx <= 1e-12:
        return None
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    slope = sxy / sxx
    intercept = my - slope * mx
    ss_tot = sum((y - my) ** 2 for y in ys)
    ss_res = sum((y - (intercept + slope * x)) ** 2 for x, y in zip(xs, ys))
    r2 = 1.0 - (ss_res / ss_tot) if ss_tot > 1e-12 else 0.0
    return {
        "n": n,
        "slope": round(slope, 6),
        "intercept": round(intercept, 6),
        "r2": round(r2, 4),
    }


def bootstrap_ols(
    xs: list[float], ys: list[float], n_boot: int = 1000, seed: int = 42
) -> dict[str, Any] | None:
    """OLS fit plus non-parametric bootstrap 95% CI for slope and intercept."""
    base = ols_fit(xs, ys)
    if not base:
        return None
    n = len(xs)
    if n < 3:
        return {**base, "slope_ci95": None, "intercept_ci95": None}
    rng = random.Random(seed)
    slopes: list[float] = []
    intercepts: list[float] = []
    for _ in range(n_boot):
        idxs = [rng.randrange(n) for _ in range(n)]
        bx = [xs[i] for i in idxs]
        by = [ys[i] for i in idxs]
        fit = ols_fit(bx, by)
        if fit:
            slopes.append(fit["slope"])
            intercepts.append(fit["intercept"])
    if len(slopes) < 20:
        return {**base, "slope_ci95": None, "intercept_ci95": None}
    slopes.sort()
    intercepts.sort()
    lo_i = int(0.025 * len(slopes))
    hi_i = min(len(slopes) - 1, int(0.975 * len(slopes)))
    return {
        **base,
        "slope_ci95": [round(slopes[lo_i], 6), round(slopes[hi_i], 6)],
        "intercept_ci95": [round(intercepts[lo_i], 6), round(intercepts[hi_i], 6)],
    }


def bootstrap_mean_ci(values: list[float], n_boot: int = 1000, seed: int = 42) -> dict[str, Any]:
    clean = [v for v in values if v is not None and not math.isnan(v)]
    if not clean:
        return {"n": 0, "mean": None, "ci95": None}
    mean_v = statistics.fmean(clean)
    if len(clean) < 2:
        return {"n": len(clean), "mean": round(mean_v, 5), "ci95": None}
    rng = random.Random(seed)
    n = len(clean)
    means = sorted(
        statistics.fmean(clean[rng.randrange(n)] for _ in range(n))
        for _ in range(n_boot)
    )
    lo = means[int(0.025 * len(means))]
    hi = means[min(len(means) - 1, int(0.975 * len(means)))]
    return {"n": n, "mean": round(mean_v, 5), "ci95": [round(lo, 5), round(hi, 5)]}


# ---------------------------------------------------------------------------
# Block execution
# ---------------------------------------------------------------------------

def build_conditions(mode: str, intervals: list[float]) -> list[dict[str, Any]]:
    """Define the experimental conditions to test per round."""
    conds: list[dict[str, Any]] = [
        {"name": "anchor_bat_10s", "kind": "anchor_bat", "freq_hz": 0.1, "interval_s": 10.0, "flags": []},
    ]
    if mode in ("all", "freq"):
        for iv in sorted(intervals, reverse=True):
            name = f"freq_{iv:g}s"
            conds.append({
                "name": name,
                "kind": "powermon",
                "suite": "freq",
                "freq_hz": round(1.0 / iv, 5),
                "interval_s": iv,
                "flags": ["--quiet"],
                "tty": False,
            })
    if mode in ("all", "ablation"):
        # Avoid duplicating quiet@2s if already in freq sweep
        existing = {c["name"] for c in conds}
        if "freq_2s" not in existing:
            conds.append({
                "name": "full_quiet_2s",
                "kind": "powermon",
                "suite": "ablation",
                "freq_hz": 0.5,
                "interval_s": 2.0,
                "flags": ["--quiet"],
                "tty": False,
            })
        conds.extend([
            {
                "name": "full_tty_2s",
                "kind": "powermon",
                "suite": "ablation",
                "freq_hz": 0.5,
                "interval_s": 2.0,
                "flags": [],
                "tty": True,
            },
            {
                "name": "no_procs_2s",
                "kind": "powermon",
                "suite": "ablation",
                "freq_hz": 0.5,
                "interval_s": 2.0,
                "flags": ["--quiet", "--no-procs"],
                "tty": False,
            },
            {
                "name": "no_turbostat_2s",
                "kind": "powermon",
                "suite": "ablation",
                "freq_hz": 0.5,
                "interval_s": 2.0,
                "flags": ["--quiet", "--no-turbostat"],
                "tty": False,
            },
            {
                "name": "minimal_2s",
                "kind": "powermon",
                "suite": "ablation",
                "freq_hz": 0.5,
                "interval_s": 2.0,
                "flags": ["--minimal"],
                "tty": False,
            },
        ])
    return conds


def run_sleep_anchor(
    counters: BracketingCounters, duration_s: float, stop_flag: list[bool]
) -> dict[str, Any]:
    """True zero-observer sleep block: 0 polling during the interval."""
    p0 = counters.read_point()
    end_t = time.monotonic() + duration_s
    while not stop_flag[0]:
        rem = end_t - time.monotonic()
        if rem <= 0:
            break
        # Sleep in a single call unless interrupted by SIGINT
        time.sleep(rem)
    p1 = counters.read_point()
    diff = counters.diff(p0, p1)
    diff["bat_discharge_w"] = None
    diff["bat_samples"] = []
    return diff


def run_bat_anchor(
    counters: BracketingCounters, duration_s: float, bat_period_s: float, stop_flag: list[bool]
) -> dict[str, Any]:
    """Ultra-light wall battery anchor: reads only BAT0 V*A every bat_period_s (default 10s)."""
    bat_vals: list[float] = []
    p0 = counters.read_point()
    t0 = time.monotonic()
    next_t = t0 + min(bat_period_s, max(2.0, duration_s / 3.0))
    end_t = t0 + duration_s
    while not stop_flag[0]:
        now = time.monotonic()
        if now >= end_t:
            break
        sleep_s = min(next_t, end_t) - now
        if sleep_s > 0:
            time.sleep(sleep_s)
        if stop_flag[0]:
            break
        if time.monotonic() >= next_t - 0.05:
            w = counters.read_bat_discharge_w()
            if w is not None:
                bat_vals.append(round(w, 4))
            next_t += bat_period_s
    p1 = counters.read_point()
    diff = counters.diff(p0, p1)
    diff["bat_discharge_w"] = round(statistics.fmean(bat_vals), 5) if bat_vals else None
    diff["bat_samples"] = bat_vals
    return diff


def run_powermon_block(
    counters: BracketingCounters,
    cond: dict[str, Any],
    duration_s: float,
    subruns_dir: Path,
    round_idx: int,
    stop_flag: list[bool],
) -> dict[str, Any]:
    """Execute the real powermon.py subprocess bracketed by identical hardware counters."""
    label = f"r{round_idx}_{cond['name']}"
    cmd = [
        sys.executable,
        str(TOOLS_DIR / "powermon.py"),
        "--label", label,
        "--duration", f"{duration_s:g}",
        "--interval", f"{cond['interval_s']:g}",
        "--outdir", str(subruns_dir),
        "--no-snapshots",
        *cond["flags"],
    ]

    before_dirs = set(subruns_dir.glob("*")) if subruns_dir.exists() else set()
    p0 = counters.read_point()

    stdout_target = None if cond.get("tty") else subprocess.DEVNULL
    proc = subprocess.Popen(cmd, stdout=stdout_target, stderr=subprocess.DEVNULL)
    try:
        while proc.poll() is None:
            if stop_flag[0]:
                proc.send_signal(signal.SIGINT)
                break
            time.sleep(0.25)
        proc.wait(timeout=10.0)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()

    p1 = counters.read_point()
    diff = counters.diff(p0, p1)

    # Read powermon's own recorded BAT0 discharge samples + PC8+10% from its output dir
    after_dirs = set(subruns_dir.glob("*")) if subruns_dir.exists() else set()
    new_dirs = sorted(after_dirs - before_dirs)
    bat_vals: list[float] = []
    ts_pc810 = None
    pm_self_cpu_pct = None
    if new_dirs:
        rdir = new_dirs[-1]
        sum_p = rdir / "summary.json"
        jsonl_p = rdir / "samples.jsonl"
        if sum_p.exists():
            try:
                sdata = json.loads(sum_p.read_text(encoding="utf-8"))
                ts_pc810 = sdata.get("c_states_pct", {}).get("pkg_pc8_plus_10", {}).get("mean")
                for proc_row in sdata.get("top_cpu_processes", []):
                    if proc_row.get("comm") == "powermon (self)":
                        pm_self_cpu_pct = proc_row.get("avg_cpu_pct")
                        break
            except Exception:
                pass
        if jsonl_p.exists():
            try:
                for line in jsonl_p.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    rec = json.loads(line)
                    dw = rec.get("battery", {}).get("discharge_w")
                    if dw is not None and dw > 0:
                        bat_vals.append(float(dw))
            except Exception:
                pass

    diff["bat_discharge_w"] = round(statistics.fmean(bat_vals), 5) if bat_vals else None
    diff["bat_samples"] = bat_vals
    diff["ts_pc8_plus_10_pct"] = ts_pc810
    diff["powermon_self_cpu_pct"] = pm_self_cpu_pct
    diff["subrun_dir"] = str(new_dirs[-1]) if new_dirs else None
    return diff


# ---------------------------------------------------------------------------
# Analysis & Report Generation
# ---------------------------------------------------------------------------

def interpolate_anchor(anchors: list[tuple[float, float]], t_mid: float) -> float | None:
    """Linearly interpolate anchor metric at timestamp t_mid to cancel slow drift."""
    valid = sorted((t, v) for t, v in anchors if v is not None)
    if not valid:
        return None
    if len(valid) == 1 or t_mid <= valid[0][0]:
        return valid[0][1]
    if t_mid >= valid[-1][0]:
        return valid[-1][1]
    for (t0, v0), (t1, v1) in zip(valid, valid[1:]):
        if t0 <= t_mid <= t1:
            if t1 == t0:
                return 0.5 * (v0 + v1)
            frac = (t_mid - t0) / (t1 - t0)
            return v0 + frac * (v1 - v0)
    return valid[-1][1]


def analyze_calibration(
    meta: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any]:
    # Build anchor time curves
    sleep_pkg_anchors = [(r["t_mid"], r["rapl_package_w"]) for r in records if r["name"] == "anchor_sleep" and r.get("rapl_package_w") is not None]
    sleep_core_anchors = [(r["t_mid"], r["rapl_core_w"]) for r in records if r["name"] == "anchor_sleep" and r.get("rapl_core_w") is not None]
    sleep_cpu_anchors = [(r["t_mid"], r["cpu_busy_pct"]) for r in records if r["name"] == "anchor_sleep" and r.get("cpu_busy_pct") is not None]
    sleep_psr_anchors = [(r["t_mid"], r["psr_sleep_pct"]) for r in records if r["name"] == "anchor_sleep" and r.get("psr_sleep_pct") is not None]
    sleep_gt0_anchors = [(r["t_mid"], r["gt0_rc6_pct"]) for r in records if r["name"] == "anchor_sleep" and r.get("gt0_rc6_pct") is not None]
    bat_anchors = [(r["t_mid"], r["bat_discharge_w"]) for r in records if r["name"] == "anchor_bat_10s" and r.get("bat_discharge_w") is not None]

    # Attach drift-corrected deltas to every record
    for r in records:
        t = r["t_mid"]
        a_pkg = interpolate_anchor(sleep_pkg_anchors, t)
        a_core = interpolate_anchor(sleep_core_anchors, t)
        a_cpu = interpolate_anchor(sleep_cpu_anchors, t)
        a_psr = interpolate_anchor(sleep_psr_anchors, t)
        a_gt0 = interpolate_anchor(sleep_gt0_anchors, t)
        a_bat = interpolate_anchor(bat_anchors, t)
        r["delta_rapl_pkg_w"] = round(r["rapl_package_w"] - a_pkg, 5) if (r.get("rapl_package_w") is not None and a_pkg is not None) else None
        r["delta_rapl_core_w"] = round(r["rapl_core_w"] - a_core, 5) if (r.get("rapl_core_w") is not None and a_core is not None) else None
        r["delta_cpu_pct"] = round(r["cpu_busy_pct"] - a_cpu, 3) if (r.get("cpu_busy_pct") is not None and a_cpu is not None) else None
        r["delta_psr_pct"] = round(r["psr_sleep_pct"] - a_psr, 2) if (r.get("psr_sleep_pct") is not None and a_psr is not None) else None
        r["delta_gt0_rc6_pct"] = round(r["gt0_rc6_pct"] - a_gt0, 2) if (r.get("gt0_rc6_pct") is not None and a_gt0 is not None) else None
        r["delta_bat_w"] = round(r["bat_discharge_w"] - a_bat, 5) if (r.get("bat_discharge_w") is not None and a_bat is not None) else None

    # Group by condition name
    by_name: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in records:
        by_name[r["name"]].append(r)

    per_condition: dict[str, dict[str, Any]] = {}
    for name, rows in by_name.items():
        all_bat_samples = [w for r in rows for w in (r.get("bat_samples") or [])]
        sample_cond = rows[0]
        per_condition[name] = {
            "kind": sample_cond["kind"],
            "freq_hz": sample_cond["freq_hz"],
            "interval_s": sample_cond["interval_s"],
            "flags": sample_cond.get("flags", []),
            "blocks": len(rows),
            "rapl_pkg_w": bootstrap_mean_ci([r["rapl_package_w"] for r in rows if r.get("rapl_package_w") is not None]),
            "delta_rapl_pkg_w": bootstrap_mean_ci([r["delta_rapl_pkg_w"] for r in rows if r.get("delta_rapl_pkg_w") is not None]),
            "rapl_core_w": bootstrap_mean_ci([r["rapl_core_w"] for r in rows if r.get("rapl_core_w") is not None]),
            "delta_rapl_core_w": bootstrap_mean_ci([r["delta_rapl_core_w"] for r in rows if r.get("delta_rapl_core_w") is not None]),
            "bat_discharge_w": bootstrap_mean_ci(all_bat_samples) if all_bat_samples else bootstrap_mean_ci([r["bat_discharge_w"] for r in rows if r.get("bat_discharge_w") is not None]),
            "delta_bat_w": bootstrap_mean_ci([r["delta_bat_w"] for r in rows if r.get("delta_bat_w") is not None]),
            "cpu_busy_pct": bootstrap_mean_ci([r["cpu_busy_pct"] for r in rows if r.get("cpu_busy_pct") is not None]),
            "delta_cpu_pct": bootstrap_mean_ci([r["delta_cpu_pct"] for r in rows if r.get("delta_cpu_pct") is not None]),
            "intr_per_s": bootstrap_mean_ci([r["intr_per_s"] for r in rows if r.get("intr_per_s") is not None]),
            "ctxt_per_s": bootstrap_mean_ci([r["ctxt_per_s"] for r in rows if r.get("ctxt_per_s") is not None]),
            "gt0_rc6_pct": bootstrap_mean_ci([r["gt0_rc6_pct"] for r in rows if r.get("gt0_rc6_pct") is not None]),
            "psr_sleep_pct": bootstrap_mean_ci([r["psr_sleep_pct"] for r in rows if r.get("psr_sleep_pct") is not None]),
            "delta_psr_pct": bootstrap_mean_ci([r["delta_psr_pct"] for r in rows if r.get("delta_psr_pct") is not None]),
            "ts_pc8_plus_10_pct": bootstrap_mean_ci([r["ts_pc8_plus_10_pct"] for r in rows if r.get("ts_pc8_plus_10_pct") is not None]),
        }

    # Frequency-sweep regression: delta_rapl_pkg_w(f) = P_const + E_sample * f
    freq_rows = [r for r in records if r.get("suite") == "freq"]
    freq_models: dict[str, Any] = {}

    # 1) RAPL Package overhead vs frequency (active-only: isolates E_sample slope + P_const intercept!)
    fx_rapl = [r["freq_hz"] for r in freq_rows if r.get("delta_rapl_pkg_w") is not None]
    fy_rapl = [r["delta_rapl_pkg_w"] for r in freq_rows if r.get("delta_rapl_pkg_w") is not None]
    if len(set(fx_rapl)) >= 2:
        fit = bootstrap_ols(fx_rapl, fy_rapl)
        if fit:
            freq_models["rapl_pkg_active_vs_freq"] = {
                **fit,
                "energy_per_sample_mj": round(fit["slope"] * 1000.0, 2),
                "const_overhead_mw": round(fit["intercept"] * 1000.0, 2),
            }

    # 1b) RAPL Core overhead vs frequency (lowest-noise CPU core signal!)
    fx_core = [r["freq_hz"] for r in freq_rows if r.get("delta_rapl_core_w") is not None]
    fy_core = [r["delta_rapl_core_w"] for r in freq_rows if r.get("delta_rapl_core_w") is not None]
    if len(set(fx_core)) >= 2:
        fit = bootstrap_ols(fx_core, fy_core)
        if fit:
            freq_models["rapl_core_active_vs_freq"] = {
                **fit,
                "energy_per_sample_mj": round(fit["slope"] * 1000.0, 2),
                "const_overhead_mw": round(fit["intercept"] * 1000.0, 2),
            }

    # 2) Wall BAT0 overhead vs frequency (active-only)
    fx_bat = [r["freq_hz"] for r in freq_rows if r.get("delta_bat_w") is not None]
    fy_bat = [r["delta_bat_w"] for r in freq_rows if r.get("delta_bat_w") is not None]
    if len(set(fx_bat)) >= 2:
        fit = bootstrap_ols(fx_bat, fy_bat)
        if fit:
            freq_models["bat_wall_active_vs_freq"] = {
                **fit,
                "energy_per_sample_mj": round(fit["slope"] * 1000.0, 2),
                "const_overhead_mw": round(fit["intercept"] * 1000.0, 2),
            }

    # 3) CPU busy % overhead vs frequency (always available, even without root or on AC!)
    fx_cpu = [r["freq_hz"] for r in freq_rows if r.get("delta_cpu_pct") is not None]
    fy_cpu = [r["delta_cpu_pct"] for r in freq_rows if r.get("delta_cpu_pct") is not None]
    if len(set(fx_cpu)) >= 2:
        fit = bootstrap_ols(fx_cpu, fy_cpu)
        if fit:
            freq_models["cpu_busy_pct_vs_freq"] = fit

    # Component ablation attribution (all at 2s)
    quiet_key = "freq_2s" if "freq_2s" in per_condition else "full_quiet_2s"

    def sub_metric(name_a: str, name_b: str, metric: str) -> float | None:
        if name_a not in per_condition or name_b not in per_condition:
            return None
        va = per_condition[name_a][metric]["mean"]
        vb = per_condition[name_b][metric]["mean"]
        if va is None or vb is None:
            return None
        return round(va - vb, 5)

    ablation: dict[str, dict[str, float | None]] = {}
    pairs = [
        ("terminal_stdout_redraw", "full_tty_2s", quiet_key),
        ("proc_pid_scanner", quiet_key, "no_procs_2s"),
        ("turbostat_child", quiet_key, "no_turbostat_2s"),
        ("all_optional_collectors", quiet_key, "minimal_2s"),
    ]
    for label, a_name, b_name in pairs:
        if a_name in per_condition and b_name in per_condition:
            ablation[label] = {
                "delta_rapl_pkg_w": sub_metric(a_name, b_name, "delta_rapl_pkg_w"),
                "delta_bat_w": sub_metric(a_name, b_name, "delta_bat_w"),
                "delta_cpu_pct": sub_metric(a_name, b_name, "delta_cpu_pct"),
                "delta_psr_pct": sub_metric(a_name, b_name, "delta_psr_pct"),
            }

    # Canonical overhead lookup table for analyze.py --calibration
    overhead_model = {
        "preferred_source": (
            "bat_wall" if per_condition.get(quiet_key, {}).get("delta_bat_w", {}).get("mean") is not None
            else ("rapl_pkg" if per_condition.get(quiet_key, {}).get("delta_rapl_pkg_w", {}).get("mean") is not None else "none")
        ),
        "freq_model_bat": freq_models.get("bat_wall_active_vs_freq"),
        "freq_model_rapl": freq_models.get("rapl_pkg_active_vs_freq"),
        "quiet_2s_key": quiet_key,
        "by_condition_w": {
            name: {
                "interval_s": info["interval_s"],
                "flags": info["flags"],
                "delta_bat_w": info["delta_bat_w"]["mean"],
                "delta_rapl_pkg_w": info["delta_rapl_pkg_w"]["mean"],
            }
            for name, info in per_condition.items()
            if info["kind"] == "powermon"
        },
    }

    return {
        "meta": meta,
        "per_condition": per_condition,
        "frequency_models": freq_models,
        "component_ablation": ablation,
        "overhead_model": overhead_model,
        "blocks": [
            {k: v for k, v in r.items() if k != "bat_samples"} for r in records
        ],
    }


def render_calibration_md(cal: dict[str, Any]) -> str:
    m = cal["meta"]
    pc = cal["per_condition"]
    fm = cal["frequency_models"]
    ab = cal["component_ablation"]

    def mw(val: float | None) -> str:
        if val is None:
            return "—"
        return f"{val * 1000.0:+.1f} mW"

    def w_str(val: float | None) -> str:
        if val is None:
            return "—"
        return f"{val:.3f} W"

    lines: list[str] = []
    lines.append(f"# powershock · Self-Overhead Calibration Report (`{m.get('label', 'calibration')}`)\n")
    lines.append(
        f"- **Started:** `{m['started_iso']}` | **Rounds:** `{m['rounds']}` × `{m['block_duration_s']}s` blocks (`{m['settle_s']}s` settle) | **Total:** `{m['elapsed_min']:.1f} min`"
    )
    lines.append(
        f"- **Privileged (root):** `{m['is_root']}` | **Mode:** `{m['mode']}` | **AC connected:** `{m['ac_connected_any']}`"
    )
    lines.append("")

    if m["ac_connected_any"]:
        lines.append("> **Note:** AC power was connected during this calibration — wall battery deltas (`ΔBAT`) are unavailable; RAPL & CPU deltas are still valid.\n")
    if not m["is_root"]:
        lines.append("> **Note:** Run without `sudo` — Intel RAPL and `i915` PSR counters were unavailable. Re-run with `sudo` on battery for milliwatt-precision calibration.\n")

    lines.append("## Per-Mode Measured Overhead (Drift-Corrected vs. Zero-Observer Anchors)\n")
    lines.append("| Condition | Rate (Hz) | RAPL Pkg (W) | **ΔRAPL Core** | Wall BAT (W) | **ΔWall BAT** | ΔCPU (%) | PSR Sleep (%) | gt0 RC6 (%) | PC8+10 (%) |")
    lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |")

    ordered = sorted(
        pc.items(),
        key=lambda kv: (0 if kv[0] == "anchor_sleep" else (1 if kv[0] == "anchor_bat_10s" else 2), kv[1]["freq_hz"], kv[0]),
    )
    for name, info in ordered:
        lines.append(
            f"| `{name}` | {info['freq_hz']:.2f} | {w_str(info['rapl_pkg_w']['mean'])} | "
            f"**{mw(info['delta_rapl_core_w']['mean'])}** | {w_str(info['bat_discharge_w']['mean'])} | "
            f"**{mw(info['delta_bat_w']['mean'])}** | "
            f"{pm.fmt_num(info['delta_cpu_pct']['mean'], 2, '%')} | "
            f"{pm.fmt_num(info['psr_sleep_pct']['mean'], 1, '%')} | "
            f"{pm.fmt_num(info['gt0_rc6_pct']['mean'], 1, '%')} | "
            f"{pm.fmt_num(info['ts_pc8_plus_10_pct']['mean'], 1, '%')} |"
        )
    lines.append("")

    lines.append("## Sampling-Rate Bootstrap Model ($\\Delta P(f) = P_{\\text{const}} + E_{\\text{sample}} \\cdot f$)\n")
    if fm:
        if "rapl_core_active_vs_freq" in fm:
            f_rc = fm["rapl_core_active_vs_freq"]
            lines.append(
                f"- **RAPL Core model (cleanest CPU signal):** $E_{{\\text{{sample}}}} = \\mathbf{{{f_rc['energy_per_sample_mj']:.1f}\\text{{ mJ/sample}}}}$, "
                f"$P_{{\\text{{const}}}} = \\mathbf{{{f_rc['const_overhead_mw']:+.1f}\\text{{ mW}}}}$, $R^2 = {f_rc['r2']:.3f}$"
            )
        if "rapl_pkg_active_vs_freq" in fm:
            f_r = fm["rapl_pkg_active_vs_freq"]
            ci_s = f" (95% CI: `[{f_r['slope_ci95'][0]*1000:.1f}, {f_r['slope_ci95'][1]*1000:.1f}] mJ`)" if f_r.get("slope_ci95") else ""
            lines.append(
                f"- **RAPL Package model:** $E_{{\\text{{sample}}}} = \\mathbf{{{f_r['energy_per_sample_mj']:.1f}\\text{{ mJ/sample}}}}${ci_s}, "
                f"$P_{{\\text{{const}}}} = \\mathbf{{{f_r['const_overhead_mw']:+.1f}\\text{{ mW}}}}$, $R^2 = {f_r['r2']:.3f}$"
            )
            for iv in (0.5, 1.0, 2.0, 5.0, 10.0):
                est_mw = f_r["const_overhead_mw"] + f_r["energy_per_sample_mj"] / iv
                lines.append(f"  - Predicted RAPL overhead at `--interval {iv:g} --quiet`: **`{est_mw:+.1f} mW`** (`{est_mw/1000.0:+.4f} W`)")
        if "bat_wall_active_vs_freq" in fm:
            f_b = fm["bat_wall_active_vs_freq"]
            lines.append(
                f"- **Wall Battery model:** $E_{{\\text{{sample}}}} = \\mathbf{{{f_b['energy_per_sample_mj']:.1f}\\text{{ mJ/sample}}}}$, "
                f"$P_{{\\text{{const}}}} = \\mathbf{{{f_b['const_overhead_mw']:+.1f}\\text{{ mW}}}}$, $R^2 = {f_b['r2']:.3f}$"
            )
        if "cpu_busy_pct_vs_freq" in fm:
            f_c = fm["cpu_busy_pct_vs_freq"]
            lines.append(
                f"- **CPU Busy % model:** `+{f_c['slope']:.3f}%` CPU per Hz (`{f_c['intercept']:+.3f}%` constant, $R^2 = {f_c['r2']:.3f}$)"
            )
    else:
        lines.append("*(Frequency sweep not run or insufficient valid data points.)*")
    lines.append("")

    if ab:
        lines.append("## Collector Component Attribution (at 2.0s interval)\n")
        lines.append("| Component | ΔRAPL Pkg | ΔWall BAT | ΔCPU % | ΔPSR Sleep % |")
        lines.append("| --- | ---: | ---: | ---: | ---: |")
        for comp, vals in ab.items():
            lines.append(
                f"| `{comp}` | {mw(vals['delta_rapl_pkg_w'])} | {mw(vals['delta_bat_w'])} | "
                f"{pm.fmt_num(vals['delta_cpu_pct'], 2, '%')} | {pm.fmt_num(vals['delta_psr_pct'], 1, '%')} |"
            )
        lines.append("")

    lines.append("## Using This Calibration in Analysis\n")
    lines.append("Pass `calibration.json` to `analyze.py` to display both raw and monitor-overhead-corrected Watts:\n")
    lines.append("```bash")
    lines.append(f"python3 ~/powershock/tools/analyze.py ~/powershock/logs/*baseline-yt-* --calibration {m['run_dir']}/calibration.json")
    lines.append("```\n")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# CLI Entrypoint
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Self-bootstrapping observer-effect calibrator for powershock/powermon.py."
    )
    parser.add_argument("--label", default="calibration", help="Label suffix for the output directory (default: calibration)")
    parser.add_argument("--mode", choices=("all", "freq", "ablation"), default="all", help="Calibration suite to run (default: all)")
    parser.add_argument("--rounds", type=int, default=2, help="Number of ABBA interleaved rounds (default: 2)")
    parser.add_argument("--block-duration", default="45s", help="Duration of each test block (default: 45s)")
    parser.add_argument("--settle", type=float, default=5.0, help="Quiet settle gap in seconds between blocks (default: 5.0)")
    parser.add_argument("--warmup", type=float, default=15.0, help="Initial quiet warmup seconds before Block 1 (default: 15.0)")
    parser.add_argument("--intervals", default="5,2,1,0.5", help="Comma-separated intervals in seconds for frequency sweep (default: 5,2,1,0.5)")
    parser.add_argument("--quick", action="store_true", help="Fast preset: --rounds 2 --block-duration 20s --settle 3")
    parser.add_argument("--full", action="store_true", help="Full preset (default): --rounds 2 --block-duration 45s --settle 5")
    parser.add_argument("--outdir", default=None, help="Parent log directory (default: ~/powershock/logs)")
    parser.add_argument("--keep-subruns", action="store_true", help="Keep individual subrun directories under subruns/")
    args = parser.parse_args()

    if args.quick:
        args.rounds = 2
        args.block_duration = "20s"
        args.settle = 3.0

    block_s = pm.parse_duration(args.block_duration)
    intervals = [float(x.strip()) for x in args.intervals.split(",") if x.strip()]

    if args.outdir:
        log_root = Path(args.outdir).expanduser()
    else:
        home_dir = Path.home()
        sudo_user = os.environ.get("SUDO_USER")
        if os.geteuid() == 0 and sudo_user:
            try:
                home_dir = Path(pwd.getpwnam(sudo_user).pw_dir)
            except KeyError:
                pass
        log_root = home_dir / "powershock" / "logs"

    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "-", args.label.strip()).strip("-") or "calibration"
    ts_slug = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    cal_dir = log_root / f"{ts_slug}_{safe_label}"
    subruns_dir = cal_dir / "subruns"
    cal_dir.mkdir(parents=True, exist_ok=True)
    subruns_dir.mkdir(parents=True, exist_ok=True)

    counters = BracketingCounters()
    conds = build_conditions(args.mode, intervals)

    # Build full interleaved schedule:
    # Each round starts with anchor_sleep, runs active conditions (reversed on odd rounds),
    # and the whole run closes with a final anchor_sleep.
    schedule: list[tuple[int, dict[str, Any]]] = []
    sleep_anchor_cond = {"name": "anchor_sleep", "kind": "anchor_sleep", "freq_hz": 0.0, "interval_s": 0.0, "flags": []}
    for r_idx in range(1, args.rounds + 1):
        schedule.append((r_idx, sleep_anchor_cond))
        round_conds = list(conds) if (r_idx % 2 == 1) else list(reversed(conds))
        for c in round_conds:
            schedule.append((r_idx, c))
    schedule.append((args.rounds + 1, sleep_anchor_cond))

    est_total_min = len(schedule) * (block_s + args.settle) / 60.0
    print("=== powershock self-overhead calibrator ===")
    print(f"Output dir : {cal_dir}")
    print(f"Suite      : mode={args.mode} | {len(schedule)} blocks ({args.rounds} ABBA rounds x {block_s:.0f}s + {args.settle:.0f}s settle)")
    print(f"Est. time  : ~{est_total_min:.1f} min")
    print(f"Privileged : {'YES (RAPL + PSR + turbostat)' if os.geteuid() == 0 else 'NO (run with sudo for RAPL/PSR precision)'}")
    ac_now = pm.read_int(counters.ac_path / "online") if counters.ac_path else None
    if ac_now == 1:
        print("WARNING    : AC adapter is PLUGGED IN! Unplug AC to measure wall battery overhead (RAPL still works).")
    print("Keep the laptop untouched and workload steady until finished. Ctrl+C stops cleanly.\n", flush=True)

    stop_flag = [False]

    def handle_sig(_s: int, _f: Any) -> None:
        stop_flag[0] = True

    signal.signal(signal.SIGINT, handle_sig)
    signal.signal(signal.SIGTERM, handle_sig)

    started_iso = dt.datetime.now().astimezone().isoformat()
    if args.warmup > 0 and not stop_flag[0]:
        print(f"Warming up / settling for {args.warmup:.0f}s before Block 1...", flush=True)
        time.sleep(args.warmup)
    t_run_start = time.monotonic()
    records: list[dict[str, Any]] = []

    for idx, (r_idx, cond) in enumerate(schedule, start=1):
        if stop_flag[0]:
            break
        print(f"[{idx:02d}/{len(schedule):02d}] Round {r_idx} · {cond['name']} ({block_s:.0f}s)...", flush=True)

        if cond["kind"] == "anchor_sleep":
            res = run_sleep_anchor(counters, block_s, stop_flag)
        elif cond["kind"] == "anchor_bat":
            res = run_bat_anchor(counters, block_s, cond["interval_s"], stop_flag)
        else:
            res = run_powermon_block(counters, cond, block_s, subruns_dir, r_idx, stop_flag)

        rec = {
            "block_idx": idx,
            "round": r_idx,
            "name": cond["name"],
            "kind": cond["kind"],
            "suite": cond.get("suite"),
            "freq_hz": cond["freq_hz"],
            "interval_s": cond["interval_s"],
            "flags": cond.get("flags", []),
            **res,
        }
        records.append(rec)

        print(
            f"        -> RAPL_Pkg:{pm.fmt_num(rec.get('rapl_package_w'), 3, 'W')} | "
            f"BAT:{pm.fmt_num(rec.get('bat_discharge_w'), 3, 'W')} | "
            f"CPU:{pm.fmt_num(rec.get('cpu_busy_pct'), 2, '%')} | "
            f"PSR:{pm.fmt_num(rec.get('psr_sleep_pct'), 1, '%')} | "
            f"gt0RC6:{pm.fmt_num(rec.get('gt0_rc6_pct'), 1, '%')}",
            flush=True,
        )

        if idx < len(schedule) and not stop_flag[0] and args.settle > 0:
            time.sleep(args.settle)

    if not args.keep_subruns and subruns_dir.exists():
        shutil.rmtree(subruns_dir, ignore_errors=True)

    elapsed_min = round((time.monotonic() - t_run_start) / 60.0, 2)
    meta = {
        "label": safe_label,
        "started_iso": started_iso,
        "ended_iso": dt.datetime.now().astimezone().isoformat(),
        "elapsed_min": elapsed_min,
        "mode": args.mode,
        "rounds": args.rounds,
        "block_duration_s": block_s,
        "settle_s": args.settle,
        "intervals": intervals,
        "is_root": os.geteuid() == 0,
        "ac_connected_any": any(r.get("ac_online") == 1 for r in records),
        "run_dir": str(cal_dir),
    }

    cal = analyze_calibration(meta, records)
    (cal_dir / "calibration.json").write_text(json.dumps(cal, indent=2) + "\n", encoding="utf-8")
    md = render_calibration_md(cal)
    (cal_dir / "calibration.md").write_text(md, encoding="utf-8")
    pm.chown_recursive_to_sudo_user(cal_dir)

    print(f"\n=== Calibration complete ({len(records)} blocks in {elapsed_min:.1f} min) ===")
    print(f"Report: {cal_dir / 'calibration.md'}\n")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
