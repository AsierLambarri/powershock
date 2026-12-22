#!/usr/bin/env python3
"""
powershock / analyze.py — Inspect and compare powermon.py telemetry runs.

Usage:
  python3 tools/analyze.py logs/20261222_*_baseline-yt-*
  python3 tools/analyze.py logs/runA logs/runB --calibration logs/*_calibration/calibration.json
  python3 tools/analyze.py logs/runA logs/runB --markdown > BASELINE_RESULTS.md
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any


def load_run(path: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    run_dir = path.parent if path.is_file() else path
    summary_path = run_dir / "summary.json"
    snap_path = run_dir / "snapshot_start.json"
    if not summary_path.exists():
        raise FileNotFoundError(f"Missing summary.json in {run_dir}")
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    snap = json.loads(snap_path.read_text(encoding="utf-8")) if snap_path.exists() else {}
    return summary, snap


def fmt(val: Any, digits: int = 2, suffix: str = "") -> str:
    if val is None:
        return "—"
    if isinstance(val, (int, float)):
        return f"{val:.{digits}f}{suffix}"
    return str(val)


def linear_fit(xs: list[float], ys: list[float]) -> tuple[float, float] | None:
    """Return (slope, intercept) for y = slope * x + intercept."""
    n = len(xs)
    if n < 2:
        return None
    mx = sum(xs) / n
    my = sum(ys) / n
    denom = sum((x - mx) ** 2 for x in xs)
    if denom <= 1e-9:
        return None
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / denom
    intercept = my - slope * mx
    return slope, intercept


def estimate_monitor_overhead_w(
    summary: dict[str, Any], cal: dict[str, Any] | None
) -> tuple[float | None, str]:
    """Estimate powermon.py self-overhead (W) for a run using calibration.json."""
    if not cal:
        return None, ""
    model = cal.get("overhead_model") or {}
    by_cond = model.get("by_condition_w") or {}
    m = summary.get("meta") or {}
    iv = float(m.get("interval_s") or 2.0)
    col = m.get("collectors") or {
        "quiet": False,
        "procs": True,
        "turbostat": True,
        "irqs": True,
        "pci_pm": True,
        "minimal": False,
    }

    def pick_w(entry: dict[str, Any]) -> tuple[float | None, str]:
        if entry.get("delta_bat_w") is not None:
            return float(entry["delta_bat_w"]), "wall"
        if entry.get("delta_rapl_pkg_w") is not None:
            return float(entry["delta_rapl_pkg_w"]), "rapl"
        return None, ""

    # 1. Exact condition match (ablation or exact interval)
    target_flags: list[str] = []
    if col.get("minimal"):
        target_flags = ["--minimal"]
    else:
        if col.get("quiet"):
            target_flags.append("--quiet")
        if not col.get("procs", True):
            target_flags.append("--no-procs")
        if not col.get("turbostat", True):
            target_flags.append("--no-turbostat")

    for name, entry in by_cond.items():
        if abs(float(entry.get("interval_s", -1)) - iv) < 1e-6 and sorted(entry.get("flags", [])) == sorted(target_flags):
            w, src = pick_w(entry)
            if w is not None:
                return w, f"{name}/{src}"

    # 2. Fallback to frequency model P_const + E_sample / interval (for quiet full mode)
    for key, src in (("freq_model_bat", "wall-fit"), ("freq_model_rapl", "rapl-fit")):
        fm = model.get(key)
        if fm and fm.get("slope") is not None and fm.get("intercept") is not None:
            w = float(fm["intercept"]) + float(fm["slope"]) / iv
            return round(w, 5), src

    return None, ""


def render_comparison(
    runs: list[tuple[dict[str, Any], dict[str, Any]]],
    cal: dict[str, Any] | None = None,
) -> str:
    lines: list[str] = []
    lines.append("# powershock · Telemetry Run Comparison\n")

    headers = ["Metric"] + [r[0]["meta"]["label"] for r in runs]
    lines.append("| " + " | ".join(headers) + " |")
    lines.append("| --- | " + " | ".join(["---:"] * len(runs)) + " |")

    def row(title: str, fn) -> None:
        vals = [fn(s, snap) for s, snap in runs]
        lines.append(f"| {title} | " + " | ".join(vals) + " |")

    # Context
    row("Duration (min)", lambda s, _: fmt(s["meta"]["elapsed_min"], 1))
    row("Privileged (root)", lambda s, _: "yes" if s["meta"]["is_root"] else "no")
    row("Tuned / EC / no_turbo", lambda _, sn: f"`{(sn.get('power_profile') or {}).get('tuned_active_profile')}` / `{(sn.get('qc71_laptop') or {}).get('performance_mode')}` / `{(sn.get('cpu') or {}).get('no_turbo')}`")
    row("Display Mode", lambda s, _: f"`{s['display_gpu'].get('active_mode') or '—'}`")
    row("**Backlight Mean (%)**", lambda s, _: fmt(s["display_gpu"]["backlight_pct"]["mean"], 1, "%"))

    # Power & Runtime
    row("**Battery Discharge Mean (W)**", lambda s, _: f"**{fmt(s['power_w']['battery_discharge']['mean'], 2)}**")
    row("Battery Discharge Median (W)", lambda s, _: fmt(s["power_w"]["battery_discharge"]["median"], 2))
    row("Battery Coulomb Avg (W)", lambda s, _: fmt(s["battery_accounting"]["coulomb_avg_w"], 2))
    if cal:
        def ov_str(s, _):
            ov, src = estimate_monitor_overhead_w(s, cal)
            return f"{ov * 1000.0:+.1f} mW ({src})" if ov is not None else "—"

        def net_w_str(s, _):
            raw = s["power_w"]["battery_discharge"]["mean"]
            ov, _ = estimate_monitor_overhead_w(s, cal)
            if raw is None or ov is None:
                return "—"
            return f"**{max(0.0, raw - max(0.0, ov)):.2f}**"

        def net_h_str(s, _):
            raw = s["power_w"]["battery_discharge"]["mean"]
            ov, _ = estimate_monitor_overhead_w(s, cal)
            full_wh = s["battery_accounting"].get("full_capacity_wh") or 99.1
            if raw is None or ov is None:
                return "—"
            net = max(0.05, raw - max(0.0, ov))
            return f"**{full_wh / net:.2f} h**"

        row("Est. Monitor Overhead", ov_str)
        row("**Bias-Corrected Net Power (W)**", net_w_str)
        row("**Bias-Corrected Runtime (99.1 Wh)**", net_h_str)
    row("**Projected Runtime (99.1 Wh)**", lambda s, _: f"**{fmt(s['battery_accounting']['projected_hours_from_mean_w'], 2, ' h')}**")
    row("Projected Runtime (Coulomb)", lambda s, _: fmt(s["battery_accounting"]["projected_hours_from_coulomb_w"], 2, " h"))
    row("RAPL Package Mean (W)", lambda s, _: fmt(s["power_w"]["rapl_package"]["mean"], 2))
    row("↳ RAPL Core / CPU (W)", lambda s, _: fmt(s["power_w"]["rapl_core"]["mean"], 2))
    row("↳ RAPL Uncore / iGPU (W)", lambda s, _: fmt(s["power_w"]["rapl_uncore"]["mean"], 2))
    row("↳ turbostat GFXWatt (W)", lambda s, _: fmt(s["power_w"]["turbostat_gfx"]["mean"], 2))
    row("**Rest-of-System (Bat − Pkg) (W)**", lambda s, _: f"**{fmt(s['power_w']['rest_of_system']['mean'], 2)}**")

    # C-states & CPU
    row("Package PC2 / PC3 (%)", lambda s, _: f"{fmt(s['c_states_pct']['pkg_pc2']['mean'], 1)} / {fmt(s['c_states_pct']['pkg_pc3']['mean'], 1)}")
    row("Package PC6 (%)", lambda s, _: fmt(s["c_states_pct"]["pkg_pc6"]["mean"], 1, "%"))
    row("**Package PC8+PC10 Deep Sleep (%)**", lambda s, _: fmt(s["c_states_pct"]["pkg_pc8_plus_10"]["mean"], 1, "%"))
    row("CPU Total Busy (%)", lambda s, _: fmt(s["cpu"]["total_pct"]["mean"], 1, "%"))
    row("P-Cores Busy / MHz", lambda s, _: f"{fmt(s['cpu']['p_cores_busy_pct']['mean'], 1)}% / {fmt(s['cpu']['p_cores_mhz']['mean'], 0)}")
    row("E-Cores Busy / MHz", lambda s, _: f"{fmt(s['cpu']['e_cores_busy_pct']['mean'], 1)}% / {fmt(s['cpu']['e_cores_mhz']['mean'], 0)}")
    row("LP E-Cores Busy / MHz", lambda s, _: f"{fmt(s['cpu']['lp_e_cores_busy_pct']['mean'], 1)}% / {fmt(s['cpu']['lp_e_cores_mhz']['mean'], 0)}")
    row("Interrupts / sec (proc/stat)", lambda s, _: fmt(s["cpu"]["intr_per_s"]["mean"], 0))

    # GPU / Display
    row("GPU gt0 (Render) RC6 Sleep (%)", lambda s, _: fmt(s["display_gpu"]["gt0_rc6_pct"]["mean"], 1, "%"))
    row("GPU gt1 (Media) RC6 Sleep (%)", lambda s, _: fmt(s["display_gpu"]["gt1_rc6_pct"]["mean"], 1, "%"))
    row("GPU gt1 (Media) Freq (MHz)", lambda s, _: fmt(s["display_gpu"]["gt1_act_mhz"]["mean"], 0))
    row("Panel Self Refresh (PSR) Sleep (%)", lambda s, _: fmt(s["display_gpu"]["psr_sleep_pct"]["mean"], 1, "%"))

    # Thermals & PCIe
    row("Fan 1 Mean RPM (Active %)", lambda s, _: f"{fmt(s['thermals_fans']['fan1_rpm']['mean'], 0)} ({fmt(s['thermals_fans']['fan1_on_pct'], 0, '%')})")
    row("Package Temp Mean / Max (°C)", lambda s, _: f"{fmt(s['thermals_fans']['temp_pkg_c']['mean'], 1)} / {fmt(s['thermals_fans']['temp_pkg_c']['max'], 1)}")
    row("Ethernet PCIe Active (%)", lambda s, _: fmt((s["runtime_pm_watched"].get("ethernet") or {}).get("active_pct_mean"), 1, "%"))
    row("SD Reader PCIe Active (%)", lambda s, _: fmt((s["runtime_pm_watched"].get("sd_reader") or {}).get("active_pct_mean"), 1, "%"))
    row("Wi-Fi RX / TX (KB/s)", lambda s, _: f"{fmt(s['io_network']['wifi_rx_kb_s']['mean'], 1)} / {fmt(s['io_network']['wifi_tx_kb_s']['mean'], 1)}")
    lines.append("")

    # Brightness slope analysis if runs span different brightness levels
    bl_bat_pts = [
        (s["display_gpu"]["backlight_pct"]["mean"], s["power_w"]["battery_discharge"]["mean"])
        for s, _ in runs
        if s["display_gpu"]["backlight_pct"]["mean"] is not None
        and s["power_w"]["battery_discharge"]["mean"] is not None
    ]
    if len(bl_bat_pts) >= 2:
        bl_span = max(x for x, _ in bl_bat_pts) - min(x for x, _ in bl_bat_pts)
        if bl_span >= 15.0:
            lines.append("## Estimated Display Backlight Power Curve\n")
            fit_tot = linear_fit([x for x, _ in bl_bat_pts], [y for _, y in bl_bat_pts])
            if fit_tot:
                slope, intercept = fit_tot
                lines.append(
                    f"- **From Total Battery W vs. Backlight %:** `{slope * 10.0:+.2f} W` per +10% brightness "
                    f"(**`{slope * 100.0:.2f} W`** full 0%→100% backlight swing; estimated 0%-backlight system floor: **`{intercept:.2f} W`**)"
                )
            bl_rest_pts = [
                (s["display_gpu"]["backlight_pct"]["mean"], s["power_w"]["rest_of_system"]["mean"])
                for s, _ in runs
                if s["display_gpu"]["backlight_pct"]["mean"] is not None
                and s["power_w"]["rest_of_system"]["mean"] is not None
            ]
            if len(bl_rest_pts) >= 2:
                fit_rest = linear_fit([x for x, _ in bl_rest_pts], [y for _, y in bl_rest_pts])
                if fit_rest:
                    slope_r, intercept_r = fit_rest
                    lines.append(
                        f"- **From Rest-of-System W (excluding CPU/iGPU) vs. Backlight %:** `{slope_r * 10.0:+.2f} W` per +10% brightness "
                        f"(**`{slope_r * 100.0:.2f} W`** 0%→100% backlight swing; non-CPU/non-backlight platform floor: **`{intercept_r:.2f} W`**)"
                    )
            lines.append("")

    # Top processes & diagnostics per run
    lines.append("## Per-Run Top Consumers & Diagnostics\n")
    for s, _ in runs:
        lbl = s["meta"]["label"]
        lines.append(f"### `{lbl}`")
        if s["meta"].get("notes"):
            lines.append(f"- **Notes:** {s['meta']['notes']}")
        top_cpu = ", ".join(f"`{p['comm']}` ({p['avg_cpu_pct']:.1f}%)" for p in s["top_cpu_processes"][:5])
        top_irq = ", ".join(f"`{i['irq']}` ({i['per_s']:.0f}/s)" for i in s["top_interrupts"][:4])
        lines.append(f"- **Top CPU:** {top_cpu or '—'}")
        lines.append(f"- **Top IRQs:** {top_irq or '—'}")
        if s["diagnostics"]:
            for d in s["diagnostics"]:
                lines.append(f"- **Flag:** {d}")
        lines.append("")

    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Analyze and compare powershock powermon runs.")
    parser.add_argument("runs", nargs="+", help="One or more run directories (or summary.json files)")
    parser.add_argument("--calibration", default=None, help="Optional calibration.json from tools/calibrate.py to subtract monitor overhead")
    parser.add_argument("--markdown", action="store_true", help="Output Markdown (default is already clean Markdown)")
    args = parser.parse_args()

    cal_data: dict[str, Any] | None = None
    if args.calibration:
        cp = Path(args.calibration).expanduser()
        if cp.is_dir():
            cp = cp / "calibration.json"
        if not cp.exists():
            print(f"Error: calibration file not found: {cp}", file=sys.stderr)
            return 1
        cal_data = json.loads(cp.read_text(encoding="utf-8"))

    loaded: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for raw in args.runs:
        p = Path(raw).expanduser()
        try:
            loaded.append(load_run(p))
        except Exception as exc:
            print(f"Error loading {p}: {exc}", file=sys.stderr)
            return 1

    print(render_comparison(loaded, cal=cal_data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
