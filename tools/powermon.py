#!/usr/bin/env python3
"""
powershock / powermon.py — Read-only continuous multi-source power telemetry logger.

Monitors every relevant hardware and software power source on Linux laptops
(specifically rich on Intel Arrow Lake-H + i915 + Slimbook/Tongfang qc71_laptop,
while degrading gracefully on other Linux hardware):

  - Battery wall power (BAT0 V*A instantaneous + Coulomb charge integration)
  - Intel RAPL power domains (package, core, uncore, dram, psys) [root]
  - Derived Rest-of-System power (Battery W - RAPL Package W) [root]
  - turbostat Package & Core C-states (PC2-PC10, C1-C7, IRQ, GFXWatt, etc.) [root]
  - Per-cluster CPU freq, utilization, and cpuidle (P-cores, E-cores, LP E-cores)
  - Intel GPU gt0 (Render) and gt1 (Media/Video Decode) freq, RC6 sleep %, throttling
  - Panel Self Refresh (i915_psr_status) & PMC core residency [root]
  - Display backlight %, fan RPM/PWM, and all hwmon/thermal_zone temperatures
  - NVMe disk throughput/IOPS/busy %, Wi-Fi & Ethernet RX/TX, audio stream status
  - PCIe & USB runtime PM duty cycles (including Ethernet, SD reader, NVMe, Wi-Fi, GPU, Audio)
  - Per-interval and run-wide top CPU processes, voluntary wakeup processes, and hardware IRQs

Strictly read-only: makes ZERO system configuration changes.

Outputs a timestamped directory under ~/powershock/logs/<timestamp>_<label>/:
  snapshot_start.json  snapshot_end.json  samples.jsonl  metrics.csv  summary.json  summary.md
"""

from __future__ import annotations

import argparse
import csv
import datetime as dt
import glob
import json
import math
import os
import pwd
import re
import shutil
import signal
import statistics
import struct
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

def read_text(path: str | Path) -> str | None:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def read_int(path: str | Path) -> int | None:
    s = read_text(path)
    if s is None:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def read_float(path: str | Path) -> float | None:
    s = read_text(path)
    if s is None:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def run_cmd(cmd: list[str], timeout: float = 3.0) -> str | None:
    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
            check=False,
        )
        out = proc.stdout.strip()
        return out if out else None
    except (OSError, subprocess.SubprocessError):
        return None


def parse_duration(spec: str) -> float:
    """Parse durations like '30m', '1800', '1h30m', '45s' into seconds."""
    s = spec.strip().lower()
    if re.fullmatch(r"\d+(\.\d+)?", s):
        return float(s)
    total = 0.0
    pos = 0
    for m in re.finditer(r"(\d+(?:\.\d+)?)\s*([hms])", s):
        if m.start() != pos:
            raise ValueError(f"Invalid duration format: {spec!r}")
        val = float(m.group(1))
        unit = m.group(2)
        total += val * {"h": 3600.0, "m": 60.0, "s": 1.0}[unit]
        pos = m.end()
    if pos != len(s) or total <= 0:
        raise ValueError(f"Invalid duration format: {spec!r}")
    return total


def parse_cpu_list(spec: str | None) -> list[int]:
    """Parse Linux CPU range strings like '0-5,14-15' into sorted ints."""
    if not spec:
        return []
    cpus: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            cpus.extend(range(int(a), int(b) + 1))
        else:
            cpus.append(int(part))
    return sorted(set(cpus))


def safe_round(val: float | None, ndigits: int = 3) -> float | None:
    if val is None or math.isnan(val) or math.isinf(val):
        return None
    return round(val, ndigits)


def calc_stats(values: list[float]) -> dict[str, float | int | None]:
    clean = [v for v in values if v is not None and not math.isnan(v) and not math.isinf(v)]
    if not clean:
        return {"n": 0, "mean": None, "median": None, "p10": None, "p90": None, "min": None, "max": None}
    s = sorted(clean)
    n = len(s)
    def pct(p: float) -> float:
        idx = (n - 1) * p
        lo = int(math.floor(idx))
        hi = min(n - 1, int(math.ceil(idx)))
        frac = idx - lo
        return s[lo] * (1.0 - frac) + s[hi] * frac

    return {
        "n": n,
        "mean": round(statistics.fmean(s), 4),
        "median": round(statistics.median(s), 4),
        "p10": round(pct(0.10), 4),
        "p90": round(pct(0.90), 4),
        "min": round(s[0], 4),
        "max": round(s[-1], 4),
    }


def fmt_num(val: float | None, digits: int = 2, suffix: str = "") -> str:
    if val is None:
        return "—"
    return f"{val:.{digits}f}{suffix}"


def chown_recursive_to_sudo_user(path: Path) -> None:
    if os.geteuid() != 0:
        return
    sudo_uid = os.environ.get("SUDO_UID")
    sudo_gid = os.environ.get("SUDO_GID")
    if not sudo_uid or not sudo_gid:
        return
    try:
        uid, gid = int(sudo_uid), int(sudo_gid)
        os.chown(path, uid, gid)
        for root, dirs, files in os.walk(path):
            for name in dirs:
                os.chown(os.path.join(root, name), uid, gid)
            for name in files:
                os.chown(os.path.join(root, name), uid, gid)
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Hardware discovery
# ---------------------------------------------------------------------------

def discover_battery() -> Path | None:
    for p in sorted(Path("/sys/class/power_supply").glob("BAT*")):
        if p.is_dir():
            return p
    return None


def discover_ac() -> Path | None:
    for p in sorted(Path("/sys/class/power_supply").glob("*")):
        if read_text(p / "type") == "Mains":
            return p
    return None


def discover_intel_drm_card() -> tuple[str | None, Path | None]:
    for card in sorted(Path("/sys/class/drm").glob("card[0-9]*")):
        if "-" in card.name:
            continue
        vendor = read_text(card / "device/vendor")
        if vendor == "0x8086":
            return card.name, card
    return None, None


def discover_backlight() -> Path | None:
    for p in sorted(Path("/sys/class/backlight").glob("*")):
        if p.is_dir():
            return p
    return None


def discover_cpu_clusters() -> dict[str, list[int]]:
    """Classify CPUs into p_cores, e_cores, lp_e_cores (Intel Arrow/Meteor Lake aware)."""
    p_cores = parse_cpu_list(read_text("/sys/devices/cpu_core/cpus"))
    e_cores = parse_cpu_list(read_text("/sys/devices/cpu_atom/cpus"))
    lp_e_cores = parse_cpu_list(read_text("/sys/devices/cpu_lowpower/cpus"))

    if p_cores or e_cores or lp_e_cores:
        clusters: dict[str, list[int]] = {}
        if p_cores:
            clusters["p_cores"] = p_cores
        if e_cores:
            clusters["e_cores"] = e_cores
        if lp_e_cores:
            clusters["lp_e_cores"] = lp_e_cores
        return clusters

    # Generic fallback: group online CPUs by base_frequency or cpuinfo_max_freq
    by_freq: dict[int, list[int]] = defaultdict(list)
    for cpu_dir in sorted(Path("/sys/devices/system/cpu").glob("cpu[0-9]*")):
        cid = int(cpu_dir.name[3:])
        freq = (
            read_int(cpu_dir / "cpufreq/base_frequency")
            or read_int(cpu_dir / "cpufreq/cpuinfo_max_freq")
            or 0
        )
        by_freq[freq].append(cid)

    freqs_desc = sorted(by_freq.keys(), reverse=True)
    if len(freqs_desc) == 1:
        return {"all_cores": sorted(by_freq[freqs_desc[0]])}
    names = ["p_cores", "e_cores", "lp_e_cores"]
    return {
        (names[i] if i < len(names) else f"cluster_{i}"): sorted(by_freq[f])
        for i, f in enumerate(freqs_desc)
    }


def discover_hwmons() -> dict[str, list[Path]]:
    res: dict[str, list[Path]] = defaultdict(list)
    for h in sorted(Path("/sys/class/hwmon").glob("hwmon*")):
        name = read_text(h / "name")
        if name:
            res[name].append(h)
    return dict(res)


def discover_rapl_domains() -> list[dict[str, Any]]:
    domains: list[dict[str, Any]] = []
    base = Path("/sys/class/powercap")
    if not base.exists():
        return domains
    for d in sorted(base.glob("intel-rapl:*")):
        name = read_text(d / "name")
        energy = read_int(d / "energy_uj")
        max_range = read_int(d / "max_energy_range_uj")
        if name is None:
            continue
        key = name.replace("-", "_")
        if d.name == "intel-rapl:0":
            key = "package"
        domains.append({
            "id": d.name,
            "key": key,
            "name": name,
            "path": d,
            "readable": energy is not None,
            "max_range_uj": max_range or (1 << 32),
            "enabled": read_int(d / "enabled"),
            "pl1_uw": read_int(d / "constraint_0_power_limit_uw"),
            "pl2_uw": read_int(d / "constraint_1_power_limit_uw"),
        })
    return domains


def discover_net_ifaces() -> dict[str, str]:
    """Map interface name -> 'wifi' | 'ethernet'."""
    out: dict[str, str] = {}
    for p in sorted(Path("/sys/class/net").glob("*")):
        name = p.name
        if name == "lo":
            continue
        if (p / "wireless").exists() or (p / "phy80211").exists():
            out[name] = "wifi"
        elif (p / "device").exists():
            out[name] = "ethernet"
    return out


def discover_nvme_disks() -> list[str]:
    disks = []
    for p in sorted(Path("/sys/block").glob("nvme*n*")):
        disks.append(p.name)
    return disks


def discover_watched_pci_devices() -> list[dict[str, str]]:
    """Select key PCIe devices whose runtime PM directly impacts laptop power."""
    watched_drivers = {
        "dwmac-motorcomm": "ethernet",
        "r8169": "ethernet",
        "igc": "ethernet",
        "e1000e": "ethernet",
        "sdhci-pci": "sd_reader",
        "rtsx_pci": "sd_reader",
        "nvme": "nvme",
        "iwlwifi": "wifi",
        "i915": "gpu",
        "xe": "gpu",
        "snd_hda_intel": "audio",
        "sof-audio-pci-intel-mtl": "audio",
        "intel_vpu": "npu",
        "thunderbolt": "thunderbolt",
    }
    found: list[dict[str, str]] = []
    seen_bdfs: set[str] = set()
    for dev in sorted(Path("/sys/bus/pci/devices").glob("*")):
        bdf = dev.name
        drv_link = dev / "driver"
        drv = os.path.basename(os.readlink(drv_link)) if drv_link.is_symlink() else "none"
        if drv in watched_drivers:
            role = watched_drivers[drv]
            found.append({"bdf": bdf, "driver": drv, "role": role, "path": str(dev)})
            seen_bdfs.add(bdf)
            # Also watch parent PCIe root port for external/discrete endpoints (eth, sd, nvme)
            if role in ("ethernet", "sd_reader", "nvme"):
                parent = dev.resolve().parent
                pbdf = parent.name
                if re.match(r"^[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\.[0-9a-f]$", pbdf) and pbdf not in seen_bdfs:
                    pdrv = (
                        os.path.basename(os.readlink(parent / "driver"))
                        if (parent / "driver").is_symlink()
                        else "none"
                    )
                    found.append({
                        "bdf": pbdf,
                        "driver": pdrv,
                        "role": f"{role}_rootport",
                        "path": str(parent),
                    })
                    seen_bdfs.add(pbdf)
    return found


def parse_edid_summary(card_name: str | None) -> dict[str, Any] | None:
    if not card_name:
        return None
    for edid_path in sorted(Path("/sys/class/drm").glob(f"{card_name}-eDP*/edid")):
        try:
            data = edid_path.read_bytes()
        except OSError:
            continue
        if len(data) < 128:
            continue
        mfg = struct.unpack(">H", data[8:10])[0]
        mfg_str = "".join(chr(((mfg >> s) & 31) + 64) for s in (10, 5, 0))
        prod = struct.unpack("<H", data[10:12])[0]
        panel_name = None
        v_range = None
        for i in range(54, 126, 18):
            d = data[i:i + 18]
            if d[0:2] == b"\x00\x00":
                if d[3] == 0xFC:
                    panel_name = d[5:].decode("ascii", errors="replace").strip()
                elif d[3] == 0xFD:
                    v_range = f"{d[5]}-{d[6]} Hz"
        modes = (read_text(edid_path.parent / "modes") or "").splitlines()
        return {
            "connector": edid_path.parent.name,
            "edid_id": f"{mfg_str}{prod:04X}",
            "panel_name": panel_name,
            "size_cm": f"{data[21]}x{data[22]}",
            "vrr_range": v_range,
            "modes": modes,
        }
    return None


def query_kscreen_doctor() -> dict[str, Any] | None:
    """Attempt to query active KDE Wayland display mode (works even under sudo)."""
    if not shutil.which("kscreen-doctor"):
        return None
    cmd = ["kscreen-doctor", "-o"]
    if os.geteuid() == 0 and os.environ.get("SUDO_USER") and os.environ.get("SUDO_UID"):
        sudo_user = os.environ["SUDO_USER"]
        sudo_uid = os.environ["SUDO_UID"]
        runtime_dir = f"/run/user/{sudo_uid}"
        wayland = "wayland-0"
        for sock in sorted(Path(runtime_dir).glob("wayland-[0-9]*")):
            if not sock.name.endswith(".lock"):
                wayland = sock.name
                break
        if shutil.which("runuser"):
            cmd = [
                "runuser", "-u", sudo_user, "--",
                "env", f"XDG_RUNTIME_DIR={runtime_dir}", f"WAYLAND_DISPLAY={wayland}",
                "kscreen-doctor", "-o",
            ]
    raw = run_cmd(cmd, timeout=3.0)
    if not raw:
        return None
    # Strip ANSI escape codes
    clean = re.sub(r"\x1b\[[0-9;]*m", "", raw)
    active_mode = None
    scale = None
    vrr = None
    for line in clean.splitlines():
        if "*" in line and "@" in line:
            m = re.search(r"(\d+x\d+@\d+(?:\.\d+)?)\*", line)
            if m:
                active_mode = m.group(1)
        if "Scale:" in line:
            m = re.search(r"Scale:\s*([\d.]+)", line)
            if m:
                scale = float(m.group(1))
        if "VRR:" in line or "Adaptive" in line:
            vrr = line.strip()
    return {"active_mode": active_mode, "scale": scale, "vrr": vrr, "raw": clean[:1500]}


# ---------------------------------------------------------------------------
# Background turbostat streamer (when running as root)
# ---------------------------------------------------------------------------

class TurbostatReader:
    """Runs `turbostat -q -S -i <interval>` in a background thread and parses each summary line."""

    def __init__(self, interval: float) -> None:
        self.interval = interval
        self.proc: subprocess.Popen[str] | None = None
        self.thread: threading.Thread | None = None
        self.lock = threading.Lock()
        self.latest: dict[str, float] | None = None
        self.latest_ts: float = 0.0
        self.headers: list[str] = []
        self.active = False
        self.error: str | None = None

    def start(self) -> bool:
        if os.geteuid() != 0:
            self.error = "requires root (sudo)"
            return False
        tbin = shutil.which("turbostat")
        if not tbin:
            self.error = "turbostat not installed"
            return False

        cmd: list[str] = []
        stdbuf = shutil.which("stdbuf")
        if stdbuf:
            cmd.extend([stdbuf, "-oL"])
        cmd.extend([tbin, "-q", "-S", "-i", f"{self.interval:.2f}"])

        try:
            self.proc = subprocess.Popen(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                bufsize=1,
            )
        except OSError as exc:
            self.error = str(exc)
            return False

        self.active = True
        self.thread = threading.Thread(target=self._reader_loop, daemon=True)
        self.thread.start()
        return True

    def _reader_loop(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        for raw_line in self.proc.stdout:
            line = raw_line.strip()
            if not line:
                continue
            parts = line.split()
            # Header lines contain column names (anything other than numbers, '-', nan, inf)
            is_header = any(
                not re.fullmatch(r"[-+]?\d+(?:\.\d+)?|-|nan|inf|-inf", p, re.IGNORECASE)
                for p in parts
            )
            if is_header:
                self.headers = parts
                continue
            if not self.headers or len(parts) != len(self.headers):
                continue
            parsed: dict[str, float] = {}
            for k, v in zip(self.headers, parts):
                vl = v.lower()
                if vl in ("-", "nan", "inf", "-inf"):
                    continue
                try:
                    parsed[k] = float(v)
                except ValueError:
                    pass
            if parsed:
                with self.lock:
                    self.latest = parsed
                    self.latest_ts = time.monotonic()

    def get_latest(self) -> dict[str, float] | None:
        with self.lock:
            if self.latest is None:
                return None
            # Only return if not wildly stale (> 3 intervals old)
            if time.monotonic() - self.latest_ts > max(10.0, self.interval * 3.5):
                return None
            return dict(self.latest)

    def stop(self) -> None:
        self.active = False
        if self.proc is not None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=2.0)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
            self.proc = None


# ---------------------------------------------------------------------------
# Stateful delta collectors
# ---------------------------------------------------------------------------

def read_proc_stat() -> tuple[dict[str, list[int]], int, int, int]:
    """Read /proc/stat -> ({'cpu': [...], 'cpu0': [...]}, ctxt, intr, procs_running)."""
    cpus: dict[str, list[int]] = {}
    ctxt = 0
    intr = 0
    procs_running = 0
    txt = read_text("/proc/stat")
    if not txt:
        return cpus, ctxt, intr, procs_running
    for line in txt.splitlines():
        if line.startswith("cpu"):
            parts = line.split()
            cpus[parts[0]] = [int(x) for x in parts[1:]]
        elif line.startswith("ctxt "):
            ctxt = int(line.split()[1])
        elif line.startswith("intr "):
            intr = int(line.split()[1])
        elif line.startswith("procs_running "):
            procs_running = int(line.split()[1])
    return cpus, ctxt, intr, procs_running


def read_cpuidle_times(cpu_ids: list[int]) -> dict[int, dict[str, int]]:
    """Return {cpu_id: {state_name: time_us}}."""
    out: dict[int, dict[str, int]] = {}
    for cid in cpu_ids:
        states: dict[str, int] = {}
        base = Path(f"/sys/devices/system/cpu/cpu{cid}/cpuidle")
        for sdir in base.glob("state*"):
            name = read_text(sdir / "name")
            t_us = read_int(sdir / "time")
            if name is not None and t_us is not None:
                states[name] = t_us
        out[cid] = states
    return out


def read_diskstats(disks: list[str]) -> dict[str, tuple[int, int, int, int, int]]:
    """Return {disk: (reads, sectors_read, writes, sectors_written, io_ms)}."""
    res: dict[str, tuple[int, int, int, int, int]] = {}
    target = set(disks)
    txt = read_text("/proc/diskstats")
    if not txt:
        return res
    for line in txt.splitlines():
        parts = line.split()
        if len(parts) >= 14 and parts[2] in target:
            res[parts[2]] = (
                int(parts[3]),   # reads completed
                int(parts[5]),   # sectors read (512B)
                int(parts[7]),   # writes completed
                int(parts[9]),   # sectors written (512B)
                int(parts[12]),  # ms spent doing I/Os
            )
    return res


def read_net_dev(ifaces: dict[str, str]) -> dict[str, tuple[int, int, int, int]]:
    """Return {iface: (rx_bytes, rx_pkts, tx_bytes, tx_pkts)}."""
    res: dict[str, tuple[int, int, int, int]] = {}
    txt = read_text("/proc/net/dev")
    if not txt:
        return res
    for line in txt.splitlines()[2:]:
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        name = name.strip()
        if name in ifaces:
            cols = rest.split()
            if len(cols) >= 10:
                res[name] = (int(cols[0]), int(cols[1]), int(cols[8]), int(cols[9]))
    return res


def read_interrupts() -> dict[str, int]:
    """Read /proc/interrupts -> {'<irq>:<desc>': total_count}."""
    res: dict[str, int] = {}
    txt = read_text("/proc/interrupts")
    if not txt:
        return res
    lines = txt.splitlines()
    if not lines:
        return res
    num_cpus = len(lines[0].split())
    for line in lines[1:]:
        if ":" not in line:
            continue
        irq_id, rest = line.split(":", 1)
        irq_id = irq_id.strip()
        parts = rest.split()
        if len(parts) < num_cpus:
            continue
        try:
            total = sum(int(x) for x in parts[:num_cpus])
        except ValueError:
            continue
        desc = " ".join(parts[num_cpus:]).strip()
        label = f"{irq_id}:{desc}" if desc else irq_id
        res[label] = total
    return res


def read_process_counters() -> dict[int, tuple[str, int, int]]:
    """Fast scan of /proc/<pid> -> {pid: (comm, cpu_jiffies, voluntary_ctxt_switches)}."""
    out: dict[int, tuple[str, int, int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return out
    for name in entries:
        if not name.isdigit():
            continue
        pid = int(name)
        stat_txt = read_text(f"/proc/{pid}/stat")
        if not stat_txt:
            continue
        rparen = stat_txt.rfind(")")
        lparen = stat_txt.find("(")
        if lparen < 0 or rparen < 0:
            continue
        comm = stat_txt[lparen + 1:rparen]
        fields = stat_txt[rparen + 2:].split()
        if len(fields) < 13:
            continue
        try:
            # fields[11]=utime, fields[12]=stime (after state at index 0)
            cpu_jiffies = int(fields[11]) + int(fields[12])
        except ValueError:
            continue
        v_ctxt = 0
        status_txt = read_text(f"/proc/{pid}/status")
        if status_txt:
            for sline in status_txt.splitlines():
                if sline.startswith("voluntary_ctxt_switches:"):
                    try:
                        v_ctxt = int(sline.split(":", 1)[1].strip())
                    except ValueError:
                        pass
                    break
        out[pid] = (comm, cpu_jiffies, v_ctxt)
    return out


def find_i915_psr_path(card_index: str | None) -> Path | None:
    candidates: list[Path] = []
    if card_index is not None:
        base = Path(f"/sys/kernel/debug/dri/{card_index}")
        candidates.extend([
            base / "i915_edp_psr_status",
            base / "eDP-1/i915_psr_status",
            base / "eDP-1/i915_edp_psr_status",
            base / "i915_psr_status",
        ])
    for pat in (
        "/sys/kernel/debug/dri/*/i915_edp_psr_status",
        "/sys/kernel/debug/dri/*/eDP*/i915_psr_status",
        "/sys/kernel/debug/dri/*/eDP*/i915_edp_psr_status",
        "/sys/kernel/debug/dri/*/i915_psr_status",
    ):
        for match in sorted(glob.glob(pat)):
            candidates.append(Path(match))
    for p in candidates:
        if p.exists():
            return p
    return None


def read_i915_psr(card_index: str | None) -> dict[str, Any] | None:
    p = find_i915_psr_path(card_index)
    if p is None:
        return None
    txt = read_text(p)
    if not txt:
        return None
    info: dict[str, Any] = {"debugfs_path": str(p)}
    for line in txt.splitlines():
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if k == "Sink support":
            info["sink_support"] = v
        elif k == "PSR mode":
            info["psr_mode"] = v
        elif k == "Source PSR ctl":
            info["psr_ctl"] = v
        elif k == "Source PSR status":
            info["psr_status"] = v
        elif k == "Performance counter":
            try:
                info["perf_counter"] = int(v.split()[0], 0)
            except ValueError:
                pass
        elif k == "PSR2 selective fetch":
            info["psr2_sel_fetch"] = v
    return info if len(info) > 1 else None


def read_audio_status() -> dict[str, Any]:
    active_streams = 0
    for status_file in glob.glob("/proc/asound/card*/pcm*/sub*/status"):
        txt = read_text(status_file)
        if txt and "state: RUNNING" in txt:
            active_streams += 1
    hda_status = None
    for dev in Path("/sys/bus/pci/devices").glob("*"):
        drv = os.path.basename(os.readlink(dev / "driver")) if (dev / "driver").is_symlink() else ""
        if drv in ("snd_hda_intel", "sof-audio-pci-intel-mtl"):
            hda_status = read_text(dev / "power/runtime_status")
            break
    return {"active_streams": active_streams, "hda_pm_status": hda_status}


def read_wifi_link(wifi_iface: str | None) -> dict[str, Any] | None:
    if not wifi_iface or not shutil.which("iw"):
        return None
    out = run_cmd(["iw", "dev", wifi_iface, "link"], timeout=1.5)
    if not out:
        return None
    info: dict[str, Any] = {}
    m = re.search(r"signal:\s*(-?\d+)\s*dBm", out)
    if m:
        info["signal_dbm"] = int(m.group(1))
    m = re.search(r"tx bitrate:\s*([\d.]+)\s*MBit/s", out)
    if m:
        info["tx_mbps"] = float(m.group(1))
    m = re.search(r"rx bitrate:\s*([\d.]+)\s*MBit/s", out)
    if m:
        info["rx_mbps"] = float(m.group(1))
    ps = run_cmd(["iw", "dev", wifi_iface, "get", "power_save"], timeout=1.5)
    if ps:
        info["power_save"] = ps.split(":")[-1].strip()
    return info if info else None


# ---------------------------------------------------------------------------
# System Snapshot (start & end)
# ---------------------------------------------------------------------------

def capture_snapshot(
    bat_path: Path | None,
    ac_path: Path | None,
    drm_name: str | None,
    drm_path: Path | None,
    bl_path: Path | None,
    clusters: dict[str, list[int]],
    rapl_domains: list[dict[str, Any]],
    net_ifaces: dict[str, str],
) -> dict[str, Any]:
    snap: dict[str, Any] = {
        "timestamp_iso": dt.datetime.now().astimezone().isoformat(),
        "is_root": os.geteuid() == 0,
        "uptime_s": read_float("/proc/uptime") if False else None,
    }
    up = read_text("/proc/uptime")
    if up:
        try:
            snap["uptime_s"] = round(float(up.split()[0]), 1)
        except ValueError:
            pass

    snap["system"] = {
        "vendor": read_text("/sys/class/dmi/id/sys_vendor"),
        "product": read_text("/sys/class/dmi/id/product_name"),
        "bios_version": read_text("/sys/class/dmi/id/bios_version"),
        "kernel": run_cmd(["uname", "-r"]),
        "cmdline": read_text("/proc/cmdline"),
        "os_pretty": next(
            (l.split("=", 1)[1].strip('"') for l in (read_text("/etc/os-release") or "").splitlines() if l.startswith("PRETTY_NAME=")),
            None,
        ),
    }

    snap["power_profile"] = {
        "tuned_active_profile": read_text("/etc/tuned/active_profile"),
        "tuned_profile_mode": read_text("/etc/tuned/profile_mode"),
        "tuned_ppd_base": read_text("/etc/tuned/ppd_base_profile"),
        "acpi_platform_profile": read_text("/sys/firmware/acpi/platform_profile"),
        "pcie_aspm_policy": read_text("/sys/module/pcie_aspm/parameters/policy"),
        "snd_hda_power_save": read_text("/sys/module/snd_hda_intel/parameters/power_save"),
        "nvme_apst_max_latency_us": read_int("/sys/module/nvme_core/parameters/default_ps_max_latency_us"),
        "iwlwifi_power_save": read_text("/sys/module/iwlwifi/parameters/power_save"),
        "iwlwifi_power_level": read_text("/sys/module/iwlwifi/parameters/power_level"),
        "iwlmvm_power_scheme": read_text("/sys/module/iwlmvm/parameters/power_scheme"),
        "rfkill": run_cmd(["rfkill", "list"]),
    }

    # Slimbook / qc71_laptop EC
    qc71_dir = Path("/sys/devices/platform/qc71_laptop")
    if qc71_dir.exists():
        qc71 = {}
        for f in ("performance_mode", "silent_mode", "turbo_mode", "custom_mode", "custom_tdp", "manual_control"):
            qc71[f] = read_text(qc71_dir / f)
        snap["qc71_laptop"] = qc71
    if shutil.which("slimbookctl"):
        snap["slimbookctl"] = {
            "info": run_cmd(["slimbookctl", "info"]),
            "custom_tdp": run_cmd(["slimbookctl", "get-custom-tdp"]),
            "kbd_brightness": run_cmd(["slimbookctl", "get-kbd-brightness"]),
        }

    # CPU & RAPL
    snap["cpu"] = {
        "clusters": clusters,
        "scaling_driver": read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_driver"),
        "scaling_governor": read_text("/sys/devices/system/cpu/cpu0/cpufreq/scaling_governor"),
        "epp": read_text("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
        "no_turbo": read_int("/sys/devices/system/cpu/intel_pstate/no_turbo"),
        "hwp_dynamic_boost": read_int("/sys/devices/system/cpu/intel_pstate/hwp_dynamic_boost"),
        "cpuidle_driver": read_text("/sys/devices/system/cpu/cpuidle/current_driver"),
        "rapl_domains": [
            {k: str(v) if isinstance(v, Path) else v for k, v in d.items()}
            for d in rapl_domains
        ],
    }

    # Display & GPU
    bl_cur = read_int(bl_path / "actual_brightness") if bl_path else None
    bl_max = read_int(bl_path / "max_brightness") if bl_path else None
    card_idx = drm_name.replace("card", "") if drm_name else None
    snap["display_gpu"] = {
        "drm_card": drm_name,
        "drm_driver": (
            os.path.basename(os.readlink(drm_path / "device/driver"))
            if drm_path and (drm_path / "device/driver").is_symlink()
            else None
        ),
        "edid": parse_edid_summary(drm_name),
        "kscreen": query_kscreen_doctor(),
        "backlight_raw": bl_cur,
        "backlight_max": bl_max,
        "backlight_pct": round(bl_cur * 100.0 / bl_max, 2) if (bl_cur is not None and bl_max) else None,
        "i915_psr": read_i915_psr(card_idx),
        "i915_fbc": read_text(f"/sys/kernel/debug/dri/{card_idx}/i915_fbc_status") if card_idx else None,
        "vainfo_profiles": [
            l.strip()
            for l in (run_cmd(["vainfo"], timeout=3.0) or "").splitlines()
            if "VAProfile" in l
        ],
    }

    # Battery
    if bat_path:
        v_design = read_int(bat_path / "voltage_min_design")
        c_design = read_int(bat_path / "charge_full_design")
        c_full = read_int(bat_path / "charge_full")
        c_now = read_int(bat_path / "charge_now")
        snap["battery"] = {
            "ac_online": read_int(ac_path / "online") if ac_path else None,
            "status": read_text(bat_path / "status"),
            "capacity_pct": read_int(bat_path / "capacity"),
            "cycle_count": read_int(bat_path / "cycle_count"),
            "voltage_min_design_v": safe_round(v_design / 1e6, 3) if v_design else None,
            "voltage_now_v": safe_round((read_int(bat_path / "voltage_now") or 0) / 1e6, 3),
            "charge_full_design_mah": safe_round(c_design / 1e3, 1) if c_design else None,
            "charge_full_mah": safe_round(c_full / 1e3, 1) if c_full else None,
            "charge_now_mah": safe_round(c_now / 1e3, 1) if c_now else None,
            "energy_full_design_wh": (
                safe_round((c_design / 1e6) * (v_design / 1e6), 2) if (c_design and v_design) else None
            ),
            "energy_full_wh": (
                safe_round((c_full / 1e6) * (v_design / 1e6), 2) if (c_full and v_design) else None
            ),
        }

    # PCIe full inventory
    pci_list = []
    for dev in sorted(Path("/sys/bus/pci/devices").glob("*")):
        drv = os.path.basename(os.readlink(dev / "driver")) if (dev / "driver").is_symlink() else "none"
        entry: dict[str, Any] = {
            "bdf": dev.name,
            "driver": drv,
            "control": read_text(dev / "power/control"),
            "runtime_status": read_text(dev / "power/runtime_status"),
            "l1_aspm": read_int(dev / "link/l1_aspm"),
            "l1_2_aspm": read_int(dev / "link/l1_2_aspm"),
        }
        pci_list.append(entry)
    snap["pci_devices"] = pci_list

    # lspci ASPM summary for non-root-only key devices when running as root
    if os.geteuid() == 0 and shutil.which("lspci"):
        aspm_details: dict[str, list[str]] = {}
        for item in pci_list:
            if item["driver"] in ("dwmac-motorcomm", "sdhci-pci", "nvme", "iwlwifi", "pcieport"):
                out = run_cmd(["lspci", "-vv", "-s", item["bdf"]], timeout=2.0)
                if out:
                    lines = [
                        l.strip() for l in out.splitlines()
                        if any(k in l for k in ("LnkCap:", "LnkCtl:", "L1SubCap:", "L1SubCtl1:"))
                    ]
                    if lines:
                        aspm_details[f"{item['bdf']} ({item['driver']})"] = lines
        snap["pci_aspm_lspci"] = aspm_details

    # USB devices
    usb_list = []
    for dev in sorted(Path("/sys/bus/usb/devices").glob("[0-9]*-[0-9]*")):
        prod = read_text(dev / "product")
        if prod is None:
            continue
        usb_list.append({
            "bus_id": dev.name,
            "manufacturer": read_text(dev / "manufacturer"),
            "product": prod,
            "control": read_text(dev / "power/control"),
            "runtime_status": read_text(dev / "power/runtime_status"),
        })
    snap["usb_devices"] = usb_list

    # Wi-Fi link snapshot
    wifi_if = next((k for k, v in net_ifaces.items() if v == "wifi"), None)
    snap["wifi_link"] = read_wifi_link(wifi_if)

    # PMC core (root)
    pmc_pkg = read_text("/sys/kernel/debug/pmc_core/package_cstate_show")
    if pmc_pkg:
        snap["pmc_core_package_cstate"] = pmc_pkg
    pmc_slp = read_int("/sys/kernel/debug/pmc_core/slp_s0_residency_usec")
    if pmc_slp is not None:
        snap["pmc_core_slp_s0_us"] = pmc_slp

    return snap


# ---------------------------------------------------------------------------
# CSV column layout
# ---------------------------------------------------------------------------

CSV_COLUMNS = [
    "elapsed_s", "timestamp",
    "ac_online", "bat_status", "bat_capacity_pct", "bat_voltage_v", "bat_current_a",
    "bat_power_w", "bat_discharge_w", "bat_charge_mah",
    "rapl_pkg_w", "rapl_core_w", "rapl_uncore_w", "rapl_psys_w", "rest_of_system_w",
    "ts_busy_pct", "ts_bzy_mhz", "ts_avg_mhz", "ts_irq",
    "ts_pkg_w", "ts_cor_w", "ts_gfx_w", "ts_ram_w",
    "ts_cpu_c1_pct", "ts_cpu_c6_pct", "ts_cpu_c7_pct",
    "ts_pkg_pc2_pct", "ts_pkg_pc3_pct", "ts_pkg_pc6_pct", "ts_pkg_pc8_pct", "ts_pkg_pc10_pct",
    "ts_cpu_lpi_pct", "ts_sys_lpi_pct", "ts_unc_mhz", "ts_sys_w",
    "cpu_total_pct", "cpu_user_pct", "cpu_sys_pct", "cpu_iowait_pct", "ctxt_per_s", "intr_per_s",
    "p_cores_busy_pct", "p_cores_mhz", "e_cores_busy_pct", "e_cores_mhz",
    "lp_e_cores_busy_pct", "lp_e_cores_mhz",
    "no_turbo", "epp", "qc71_perf_mode",
    "gt0_act_mhz", "gt0_rc6_pct", "gt0_throttled",
    "gt1_act_mhz", "gt1_rc6_pct", "gt1_throttled",
    "psr_status", "psr_sleep_pct",
    "backlight_pct",
    "fan1_rpm", "fan2_rpm", "pwm1",
    "temp_pkg_c", "temp_cpu_max_c", "temp_ec_c", "temp_nvme_c",
    "temp_ram0_c", "temp_ram1_c", "temp_wifi_c",
    "nvme_read_kb_s", "nvme_write_kb_s", "nvme_iops", "nvme_busy_pct",
    "wifi_rx_kb_s", "wifi_tx_kb_s", "eth_rx_kb_s", "eth_tx_kb_s",
    "audio_streams", "audio_hda_pm",
    "pci_active_cnt", "pci_suspended_cnt", "usb_active_cnt", "usb_suspended_cnt",
    "pm_eth_active_pct", "pm_sd_active_pct", "pm_nvme_active_pct",
    "pm_wifi_active_pct", "pm_gpu_active_pct", "pm_audio_active_pct",
]


def flatten_for_csv(sample: dict[str, Any]) -> dict[str, Any]:
    bat = sample["battery"]
    rapl = sample["rapl"]
    ts = sample["turbostat"] or {}
    cpu = sample["cpu"]
    cl = cpu["clusters"]
    gpu = sample["gpu"]
    gt0 = gpu.get("gt0") or {}
    gt1 = gpu.get("gt1") or {}
    psr = gpu.get("psr") or {}
    therm = sample["thermals"]
    nvme = sample["nvme"]
    net = sample["network"]
    aud = sample["audio"]
    pm = sample["runtime_pm"]
    watched = pm.get("watched") or {}

    def first_ts(*keys: str) -> float | None:
        for k in keys:
            if k in ts:
                return ts[k]
        return None

    return {
        "elapsed_s": sample["elapsed_s"],
        "timestamp": sample["timestamp"],
        "ac_online": bat["ac_online"],
        "bat_status": bat["status"],
        "bat_capacity_pct": bat["capacity_pct"],
        "bat_voltage_v": bat["voltage_v"],
        "bat_current_a": bat["current_a"],
        "bat_power_w": bat["power_w"],
        "bat_discharge_w": bat["discharge_w"],
        "bat_charge_mah": bat["charge_mah"],
        "rapl_pkg_w": rapl.get("package_w"),
        "rapl_core_w": rapl.get("core_w"),
        "rapl_uncore_w": rapl.get("uncore_w"),
        "rapl_psys_w": rapl.get("psys_w"),
        "rest_of_system_w": sample["derived"].get("rest_of_system_w"),
        "ts_busy_pct": first_ts("Busy%"),
        "ts_bzy_mhz": first_ts("Bzy_MHz"),
        "ts_avg_mhz": first_ts("Avg_MHz"),
        "ts_irq": first_ts("IRQ"),
        "ts_pkg_w": first_ts("PkgWatt"),
        "ts_cor_w": first_ts("CorWatt"),
        "ts_gfx_w": first_ts("GFXWatt"),
        "ts_ram_w": first_ts("RAMWatt"),
        "ts_cpu_c1_pct": first_ts("CPU%c1"),
        "ts_cpu_c6_pct": first_ts("CPU%c6"),
        "ts_cpu_c7_pct": first_ts("CPU%c7"),
        "ts_pkg_pc2_pct": first_ts("Pkg%pc2"),
        "ts_pkg_pc3_pct": first_ts("Pkg%pc3"),
        "ts_pkg_pc6_pct": first_ts("Pkg%pc6"),
        "ts_pkg_pc8_pct": first_ts("Pkg%pc8"),
        "ts_pkg_pc10_pct": first_ts("Pk%pc10", "Pkg%pc10"),
        "ts_cpu_lpi_pct": first_ts("CPU%LPI"),
        "ts_sys_lpi_pct": first_ts("SYS%LPI"),
        "ts_unc_mhz": first_ts("UncMHz"),
        "ts_sys_w": first_ts("SysWatt"),
        "cpu_total_pct": cpu["total_pct"],
        "cpu_user_pct": cpu["user_pct"],
        "cpu_sys_pct": cpu["sys_pct"],
        "cpu_iowait_pct": cpu["iowait_pct"],
        "ctxt_per_s": cpu["ctxt_per_s"],
        "intr_per_s": cpu["intr_per_s"],
        "p_cores_busy_pct": (cl.get("p_cores") or {}).get("busy_pct"),
        "p_cores_mhz": (cl.get("p_cores") or {}).get("avg_mhz"),
        "e_cores_busy_pct": (cl.get("e_cores") or {}).get("busy_pct"),
        "e_cores_mhz": (cl.get("e_cores") or {}).get("avg_mhz"),
        "lp_e_cores_busy_pct": (cl.get("lp_e_cores") or {}).get("busy_pct"),
        "lp_e_cores_mhz": (cl.get("lp_e_cores") or {}).get("avg_mhz"),
        "no_turbo": cpu["no_turbo"],
        "epp": cpu["epp"],
        "qc71_perf_mode": sample["ec"].get("performance_mode"),
        "gt0_act_mhz": gt0.get("act_freq_mhz"),
        "gt0_rc6_pct": gt0.get("rc6_pct"),
        "gt0_throttled": gt0.get("throttled"),
        "gt1_act_mhz": gt1.get("act_freq_mhz"),
        "gt1_rc6_pct": gt1.get("rc6_pct"),
        "gt1_throttled": gt1.get("throttled"),
        "psr_status": psr.get("psr_status"),
        "psr_sleep_pct": psr.get("psr_sleep_pct"),
        "backlight_pct": sample["display"]["backlight_pct"],
        "fan1_rpm": therm["fan1_rpm"],
        "fan2_rpm": therm["fan2_rpm"],
        "pwm1": therm["pwm1"],
        "temp_pkg_c": therm["temp_pkg_c"],
        "temp_cpu_max_c": therm["temp_cpu_max_c"],
        "temp_ec_c": therm["temp_ec_c"],
        "temp_nvme_c": therm["temp_nvme_c"],
        "temp_ram0_c": therm["temp_ram0_c"],
        "temp_ram1_c": therm["temp_ram1_c"],
        "temp_wifi_c": therm["temp_wifi_c"],
        "nvme_read_kb_s": nvme.get("read_kb_s"),
        "nvme_write_kb_s": nvme.get("write_kb_s"),
        "nvme_iops": nvme.get("iops"),
        "nvme_busy_pct": nvme.get("busy_pct"),
        "wifi_rx_kb_s": net.get("wifi_rx_kb_s"),
        "wifi_tx_kb_s": net.get("wifi_tx_kb_s"),
        "eth_rx_kb_s": net.get("eth_rx_kb_s"),
        "eth_tx_kb_s": net.get("eth_tx_kb_s"),
        "audio_streams": aud["active_streams"],
        "audio_hda_pm": aud["hda_pm_status"],
        "pci_active_cnt": pm["pci_active"],
        "pci_suspended_cnt": pm["pci_suspended"],
        "usb_active_cnt": pm["usb_active"],
        "usb_suspended_cnt": pm["usb_suspended"],
        "pm_eth_active_pct": (watched.get("ethernet") or {}).get("active_pct"),
        "pm_sd_active_pct": (watched.get("sd_reader") or {}).get("active_pct"),
        "pm_nvme_active_pct": (watched.get("nvme") or {}).get("active_pct"),
        "pm_wifi_active_pct": (watched.get("wifi") or {}).get("active_pct"),
        "pm_gpu_active_pct": (watched.get("gpu") or {}).get("active_pct"),
        "pm_audio_active_pct": (watched.get("audio") or {}).get("active_pct"),
    }


# ---------------------------------------------------------------------------
# Summary & Markdown report builder
# ---------------------------------------------------------------------------

def build_summary(
    meta: dict[str, Any],
    snap_start: dict[str, Any],
    snap_end: dict[str, Any],
    samples: list[dict[str, Any]],
    proc_cpu_totals: dict[str, float],
    proc_wakeup_totals: dict[str, int],
    irq_totals: dict[str, int],
) -> dict[str, Any]:
    elapsed_total = samples[-1]["elapsed_s"] if samples else 0.0
    hours = elapsed_total / 3600.0 if elapsed_total > 0 else 0.0

    # Extract series
    def series(getter) -> list[float]:
        out = []
        for s in samples:
            v = getter(s)
            if v is not None:
                out.append(float(v))
        return out

    discharging_samples = [s for s in samples if s["battery"]["status"] == "Discharging"]
    ac_connected_samples = [s for s in samples if s["battery"]["ac_online"] == 1]

    bat_dis_w = [s["battery"]["discharge_w"] for s in discharging_samples if s["battery"]["discharge_w"] is not None]
    bat_v = series(lambda s: s["battery"]["voltage_v"])
    rapl_pkg = series(lambda s: s["rapl"].get("package_w"))
    rapl_cor = series(lambda s: s["rapl"].get("core_w"))
    rapl_unc = series(lambda s: s["rapl"].get("uncore_w"))
    rapl_psys = series(lambda s: s["rapl"].get("psys_w"))
    rest_w = [
        s["derived"]["rest_of_system_w"]
        for s in discharging_samples
        if s["derived"].get("rest_of_system_w") is not None
    ]

    # Coulomb energy accounting
    c_start_mah = (snap_start.get("battery") or {}).get("charge_now_mah")
    c_end_mah = (snap_end.get("battery") or {}).get("charge_now_mah")
    v_design = (snap_start.get("battery") or {}).get("voltage_min_design_v") or 15.48
    full_wh = (snap_start.get("battery") or {}).get("energy_full_wh") or 99.1
    mean_v = statistics.fmean(bat_v) if bat_v else v_design

    coulomb_mah_used = None
    coulomb_wh_live_v = None
    coulomb_wh_design_v = None
    coulomb_avg_w = None
    if c_start_mah is not None and c_end_mah is not None and not ac_connected_samples:
        coulomb_mah_used = round(c_start_mah - c_end_mah, 2)
        coulomb_wh_live_v = round((coulomb_mah_used / 1000.0) * mean_v, 4)
        coulomb_wh_design_v = round((coulomb_mah_used / 1000.0) * v_design, 4)
        if hours > 0:
            coulomb_avg_w = round(coulomb_wh_live_v / hours, 3)

    # Trapezoidal integral of bat_discharge_w
    trap_wh = 0.0
    for a, b in zip(samples, samples[1:]):
        wa = a["battery"]["discharge_w"]
        wb = b["battery"]["discharge_w"]
        dt_h = (b["elapsed_s"] - a["elapsed_s"]) / 3600.0
        if wa is not None and wb is not None and dt_h > 0 and wa > 0 and wb > 0:
            trap_wh += 0.5 * (wa + wb) * dt_h
    trap_wh = round(trap_wh, 4) if trap_wh > 0 else None

    # Projected runtime on full battery
    bat_stats = calc_stats(bat_dis_w)
    ref_w = bat_stats["mean"] or coulomb_avg_w
    proj_hours_mean = round(full_wh / ref_w, 2) if (ref_w and ref_w > 0) else None
    proj_hours_coulomb = (
        round(full_wh / coulomb_avg_w, 2) if (coulomb_avg_w and coulomb_avg_w > 0) else None
    )

    # Turbostat series
    def ts_series(*keys: str) -> list[float]:
        def _get(s):
            ts = s["turbostat"] or {}
            for k in keys:
                if k in ts:
                    return ts[k]
            return None
        return series(_get)

    pc2 = ts_series("Pkg%pc2")
    pc3 = ts_series("Pkg%pc3")
    pc6 = ts_series("Pkg%pc6")
    pc8 = ts_series("Pkg%pc8")
    pc10 = ts_series("Pk%pc10", "Pkg%pc10")
    pc8_plus_10 = [
        ((s["turbostat"] or {}).get("Pkg%pc8", 0.0) + (s["turbostat"] or {}).get("Pk%pc10", (s["turbostat"] or {}).get("Pkg%pc10", 0.0)))
        for s in samples
        if s["turbostat"] and any(k in s["turbostat"] for k in ("Pkg%pc8", "Pk%pc10", "Pkg%pc10"))
    ]

    # Top processes & IRQs aggregated over run
    top_cpu_procs = [
        {
            "comm": comm,
            "cpu_seconds": round(sec, 2),
            "avg_cpu_pct": round((sec / elapsed_total) * 100.0, 2) if elapsed_total > 0 else 0.0,
        }
        for comm, sec in sorted(proc_cpu_totals.items(), key=lambda kv: kv[1], reverse=True)[:15]
    ]
    top_wakeup_procs = [
        {
            "comm": comm,
            "voluntary_ctxt_switches": cnt,
            "wakeups_per_s": round(cnt / elapsed_total, 2) if elapsed_total > 0 else 0.0,
        }
        for comm, cnt in sorted(proc_wakeup_totals.items(), key=lambda kv: kv[1], reverse=True)[:15]
    ]
    top_irqs = [
        {
            "irq": label,
            "total_count": cnt,
            "per_s": round(cnt / elapsed_total, 2) if elapsed_total > 0 else 0.0,
        }
        for label, cnt in sorted(irq_totals.items(), key=lambda kv: kv[1], reverse=True)[:12]
    ]

    # Fan active percentage
    fan1_vals = series(lambda s: s["thermals"]["fan1_rpm"])
    fan_on_pct = (
        round(100.0 * sum(1 for x in fan1_vals if x > 0) / len(fan1_vals), 1) if fan1_vals else None
    )

    # Watched PCIe active %
    watched_pm_summary: dict[str, dict[str, Any]] = {}
    all_roles: set[str] = set()
    for s in samples:
        all_roles.update((s["runtime_pm"].get("watched") or {}).keys())
    for role in sorted(all_roles):
        act_vals = series(lambda s, r=role: (s["runtime_pm"]["watched"].get(r) or {}).get("active_pct"))
        sample_entry = next(
            (s["runtime_pm"]["watched"][role] for s in samples if role in s["runtime_pm"]["watched"]),
            {},
        )
        watched_pm_summary[role] = {
            "bdf": sample_entry.get("bdf"),
            "driver": sample_entry.get("driver"),
            "control": sample_entry.get("control"),
            "active_pct_mean": calc_stats(act_vals)["mean"],
        }

    # Automated red-flag diagnostics
    flags: list[str] = []
    if ac_connected_samples:
        flags.append(
            f"AC power was connected during {len(ac_connected_samples)}/{len(samples)} samples — battery discharge numbers are incomplete/invalid."
        )
    if not meta["is_root"]:
        flags.append(
            "Run was unprivileged (no sudo): Intel RAPL watts, turbostat Package C-states, and i915 PSR status were unavailable."
        )
    pc810_mean = calc_stats(pc8_plus_10)["mean"]
    if pc810_mean is not None and pc810_mean < 10.0:
        flags.append(
            f"Low deep Package C-state residency (PC8+PC10 mean = {pc810_mean:.1f}%) — check PCIe ASPM/runtime PM blockers (e.g., Ethernet/SD reader)."
        )
    eth_pm = watched_pm_summary.get("ethernet")
    if eth_pm and eth_pm.get("active_pct_mean") is not None and eth_pm["active_pct_mean"] > 90.0:
        flags.append(
            f"Ethernet controller ({eth_pm['bdf']} / {eth_pm['driver']}) stayed active {eth_pm['active_pct_mean']:.1f}% of the run (control={eth_pm['control']})."
        )
    sd_pm = watched_pm_summary.get("sd_reader")
    if sd_pm and sd_pm.get("active_pct_mean") is not None and sd_pm["active_pct_mean"] > 90.0:
        flags.append(
            f"SD card reader ({sd_pm['bdf']} / {sd_pm['driver']}) stayed active {sd_pm['active_pct_mean']:.1f}% of the run (control={sd_pm['control']})."
        )
    gt1_rc6_mean = calc_stats(series(lambda s: (s["gpu"].get("gt1") or {}).get("rc6_pct")))["mean"]
    cpu_mean = calc_stats(series(lambda s: s["cpu"]["total_pct"]))["mean"]
    if gt1_rc6_mean is not None and gt1_rc6_mean > 98.0 and cpu_mean is not None and cpu_mean > 10.0:
        flags.append(
            f"Media engine gt1 was {gt1_rc6_mean:.1f}% asleep while CPU averaged {cpu_mean:.1f}% — if playing video, hardware VA-API decode may NOT be active!"
        )
    bl_stats = calc_stats(series(lambda s: s["display"]["backlight_pct"]))
    if bl_stats["min"] is not None and bl_stats["max"] is not None and (bl_stats["max"] - bl_stats["min"]) > 3.0:
        flags.append(
            f"Screen brightness drifted during the run ({bl_stats['min']:.1f}% -> {bl_stats['max']:.1f}%) — check KDE auto-dim."
        )
    if (snap_start.get("qc71_laptop") or {}).get("performance_mode") == "2":
        flags.append("Slimbook EC (qc71_laptop) was in Balanced mode (performance_mode=2), not Silent (1).")
    if fan_on_pct is not None and fan_on_pct > 25.0:
        flags.append(f"Primary fan ran during {fan_on_pct:.1f}% of samples (mean {calc_stats(fan1_vals)['mean']:.0f} RPM).")

    return {
        "meta": {
            **meta,
            "samples_count": len(samples),
            "discharging_samples": len(discharging_samples),
            "ac_connected_samples": len(ac_connected_samples),
            "elapsed_s": round(elapsed_total, 2),
            "elapsed_min": round(elapsed_total / 60.0, 2),
        },
        "battery_accounting": {
            "full_capacity_wh": full_wh,
            "start_capacity_pct": (snap_start.get("battery") or {}).get("capacity_pct"),
            "end_capacity_pct": (snap_end.get("battery") or {}).get("capacity_pct"),
            "start_charge_mah": c_start_mah,
            "end_charge_mah": c_end_mah,
            "coulomb_mah_used": coulomb_mah_used,
            "coulomb_wh_live_v": coulomb_wh_live_v,
            "coulomb_wh_design_v": coulomb_wh_design_v,
            "trapezoid_wh": trap_wh,
            "coulomb_avg_w": coulomb_avg_w,
            "projected_hours_from_mean_w": proj_hours_mean,
            "projected_hours_from_coulomb_w": proj_hours_coulomb,
        },
        "power_w": {
            "battery_discharge": bat_stats,
            "rapl_package": calc_stats(rapl_pkg),
            "rapl_core": calc_stats(rapl_cor),
            "rapl_uncore": calc_stats(rapl_unc),
            "rapl_psys": calc_stats(rapl_psys),
            "rest_of_system": calc_stats(rest_w),
            "turbostat_pkg": calc_stats(ts_series("PkgWatt")),
            "turbostat_cor": calc_stats(ts_series("CorWatt")),
            "turbostat_gfx": calc_stats(ts_series("GFXWatt")),
            "turbostat_ram": calc_stats(ts_series("RAMWatt")),
        },
        "c_states_pct": {
            "cpu_c1": calc_stats(ts_series("CPU%c1")),
            "cpu_c6": calc_stats(ts_series("CPU%c6")),
            "cpu_c7": calc_stats(ts_series("CPU%c7")),
            "pkg_pc2": calc_stats(pc2),
            "pkg_pc3": calc_stats(pc3),
            "pkg_pc6": calc_stats(pc6),
            "pkg_pc8": calc_stats(pc8),
            "pkg_pc10": calc_stats(pc10),
            "pkg_pc8_plus_10": calc_stats(pc8_plus_10),
        },
        "cpu": {
            "total_pct": calc_stats(series(lambda s: s["cpu"]["total_pct"])),
            "p_cores_busy_pct": calc_stats(series(lambda s: (s["cpu"]["clusters"].get("p_cores") or {}).get("busy_pct"))),
            "p_cores_mhz": calc_stats(series(lambda s: (s["cpu"]["clusters"].get("p_cores") or {}).get("avg_mhz"))),
            "e_cores_busy_pct": calc_stats(series(lambda s: (s["cpu"]["clusters"].get("e_cores") or {}).get("busy_pct"))),
            "e_cores_mhz": calc_stats(series(lambda s: (s["cpu"]["clusters"].get("e_cores") or {}).get("avg_mhz"))),
            "lp_e_cores_busy_pct": calc_stats(series(lambda s: (s["cpu"]["clusters"].get("lp_e_cores") or {}).get("busy_pct"))),
            "lp_e_cores_mhz": calc_stats(series(lambda s: (s["cpu"]["clusters"].get("lp_e_cores") or {}).get("avg_mhz"))),
            "ctxt_per_s": calc_stats(series(lambda s: s["cpu"]["ctxt_per_s"])),
            "intr_per_s": calc_stats(series(lambda s: s["cpu"]["intr_per_s"])),
            "ts_irq": calc_stats(ts_series("IRQ")),
        },
        "display_gpu": {
            "backlight_pct": bl_stats,
            "active_mode": ((snap_start.get("display_gpu") or {}).get("kscreen") or {}).get("active_mode"),
            "gt0_act_mhz": calc_stats(series(lambda s: (s["gpu"].get("gt0") or {}).get("act_freq_mhz"))),
            "gt0_rc6_pct": calc_stats(series(lambda s: (s["gpu"].get("gt0") or {}).get("rc6_pct"))),
            "gt1_act_mhz": calc_stats(series(lambda s: (s["gpu"].get("gt1") or {}).get("act_freq_mhz"))),
            "gt1_rc6_pct": calc_stats(series(lambda s: (s["gpu"].get("gt1") or {}).get("rc6_pct"))),
            "psr_sleep_pct": calc_stats(series(lambda s: (s["gpu"].get("psr") or {}).get("psr_sleep_pct"))),
        },
        "thermals_fans": {
            "fan1_rpm": calc_stats(fan1_vals),
            "fan1_on_pct": fan_on_pct,
            "temp_pkg_c": calc_stats(series(lambda s: s["thermals"]["temp_pkg_c"])),
            "temp_cpu_max_c": calc_stats(series(lambda s: s["thermals"]["temp_cpu_max_c"])),
            "temp_ec_c": calc_stats(series(lambda s: s["thermals"]["temp_ec_c"])),
            "temp_nvme_c": calc_stats(series(lambda s: s["thermals"]["temp_nvme_c"])),
            "temp_ram0_c": calc_stats(series(lambda s: s["thermals"]["temp_ram0_c"])),
            "temp_wifi_c": calc_stats(series(lambda s: s["thermals"]["temp_wifi_c"])),
        },
        "io_network": {
            "nvme_read_kb_s": calc_stats(series(lambda s: s["nvme"].get("read_kb_s"))),
            "nvme_write_kb_s": calc_stats(series(lambda s: s["nvme"].get("write_kb_s"))),
            "nvme_busy_pct": calc_stats(series(lambda s: s["nvme"].get("busy_pct"))),
            "wifi_rx_kb_s": calc_stats(series(lambda s: s["network"].get("wifi_rx_kb_s"))),
            "wifi_tx_kb_s": calc_stats(series(lambda s: s["network"].get("wifi_tx_kb_s"))),
        },
        "runtime_pm_watched": watched_pm_summary,
        "top_cpu_processes": top_cpu_procs,
        "top_wakeup_processes": top_wakeup_procs,
        "top_interrupts": top_irqs,
        "diagnostics": flags,
    }


def render_summary_markdown(summary: dict[str, Any], snap_start: dict[str, Any]) -> str:
    m = summary["meta"]
    ba = summary["battery_accounting"]
    pw = summary["power_w"]
    cs = summary["c_states_pct"]
    cpu = summary["cpu"]
    dg = summary["display_gpu"]
    tf = summary["thermals_fans"]
    io = summary["io_network"]

    lines: list[str] = []
    lines.append(f"# Power Telemetry Run: `{m['label']}`\n")
    lines.append(f"- **Started:** `{m['started_iso']}` | **Duration:** `{m['elapsed_min']:.2f} min` ({m['samples_count']} samples @ `{m['interval_s']}s`)")
    lines.append(f"- **Privileged (root):** `{m['is_root']}` | **Tuned profile:** `{(snap_start.get('power_profile') or {}).get('tuned_active_profile')}` | **EC profile:** `{(snap_start.get('qc71_laptop') or {}).get('performance_mode')}` | **no_turbo:** `{(snap_start.get('cpu') or {}).get('no_turbo')}`")
    lines.append(f"- **Display:** `{dg.get('active_mode') or 'unknown mode'}` | **Backlight:** `{fmt_num(dg['backlight_pct']['mean'], 1, '%')}` (min `{fmt_num(dg['backlight_pct']['min'], 1, '%')}`, max `{fmt_num(dg['backlight_pct']['max'], 1, '%')}`)")
    if m.get("notes"):
        lines.append(f"- **Notes:** {m['notes']}")
    lines.append("")

    if summary["diagnostics"]:
        lines.append("## Automated Diagnostics\n")
        for f in summary["diagnostics"]:
            lines.append(f"- {f}")
        lines.append("")

    # Headline power table
    lines.append("## Headline Power & Battery Life\n")
    power_rows = []
    for label, key in [
        ("**Total Battery Discharge (W)**", "battery_discharge"),
        ("Intel RAPL Package (W)", "rapl_package"),
        ("↳ RAPL Core / CPU (W)", "rapl_core"),
        ("↳ RAPL Uncore / iGPU (W)", "rapl_uncore"),
        ("↳ turbostat GFXWatt (W)", "turbostat_gfx"),
        ("**Rest-of-System (Bat − Pkg) (W)**", "rest_of_system"),
    ]:
        st = pw[key]
        if st["n"] > 0:
            power_rows.append(
                f"| {label} | {fmt_num(st['mean'])} | {fmt_num(st['median'])} | "
                f"{fmt_num(st['p10'])} | {fmt_num(st['p90'])} | {fmt_num(st['min'])} | {fmt_num(st['max'])} |"
            )
    if power_rows:
        lines.append("| Metric | Mean | Median | P10 | P90 | Min | Max |")
        lines.append("| --- | ---: | ---: | ---: | ---: | ---: | ---: |")
        lines.extend(power_rows)
    else:
        lines.append("*(No discharging or RAPL power samples recorded — check AC connection and sudo.)*")
    lines.append("")
    lines.append(
        f"- **Battery capacity change:** `{ba['start_capacity_pct']}% → {ba['end_capacity_pct']}%` "
        f"(`{fmt_num(ba['coulomb_mah_used'], 1, ' mAh')}` / `{fmt_num(ba['coulomb_wh_live_v'], 2, ' Wh')}` Coulomb-integrated, "
        f"`{fmt_num(ba['trapezoid_wh'], 2, ' Wh')}` trapezoidal)"
    )
    lines.append(
        f"- **Coulomb average power:** `{fmt_num(ba['coulomb_avg_w'], 2, ' W')}` | "
        f"**Projected runtime on {ba['full_capacity_wh']} Wh:** "
        f"**`{fmt_num(ba['projected_hours_from_mean_w'], 2, ' h')}`** (from mean W) / "
        f"**`{fmt_num(ba['projected_hours_from_coulomb_w'], 2, ' h')}`** (from Coulomb W)"
    )
    lines.append("")

    lines.append("## CPU Clusters, GPU/Media & C-States\n")
    lines.append("| Subsystem / Metric | Mean | P90 |")
    lines.append("| --- | ---: | ---: |")
    lines.append(f"| CPU Total Busy (%) | {fmt_num(cpu['total_pct']['mean'], 1, '%')} | {fmt_num(cpu['total_pct']['p90'], 1, '%')} |")
    lines.append(f"| P-Cores (`cpu0-5`) Busy % / MHz | {fmt_num(cpu['p_cores_busy_pct']['mean'], 1, '%')} / {fmt_num(cpu['p_cores_mhz']['mean'], 0)} | {fmt_num(cpu['p_cores_busy_pct']['p90'], 1, '%')} / {fmt_num(cpu['p_cores_mhz']['p90'], 0)} |")
    lines.append(f"| E-Cores (`cpu6-13`) Busy % / MHz | {fmt_num(cpu['e_cores_busy_pct']['mean'], 1, '%')} / {fmt_num(cpu['e_cores_mhz']['mean'], 0)} | {fmt_num(cpu['e_cores_busy_pct']['p90'], 1, '%')} / {fmt_num(cpu['e_cores_mhz']['p90'], 0)} |")
    lines.append(f"| LP E-Cores (`cpu14-15`) Busy % / MHz | {fmt_num(cpu['lp_e_cores_busy_pct']['mean'], 1, '%')} / {fmt_num(cpu['lp_e_cores_mhz']['mean'], 0)} | {fmt_num(cpu['lp_e_cores_busy_pct']['p90'], 1, '%')} / {fmt_num(cpu['lp_e_cores_mhz']['p90'], 0)} |")
    lines.append(f"| GPU `gt0` (Render) MHz / RC6 Sleep % | {fmt_num(dg['gt0_act_mhz']['mean'], 0)} / {fmt_num(dg['gt0_rc6_pct']['mean'], 1, '%')} | {fmt_num(dg['gt0_act_mhz']['p90'], 0)} / {fmt_num(dg['gt0_rc6_pct']['p90'], 1, '%')} |")
    lines.append(f"| GPU `gt1` (Media/Video) MHz / RC6 Sleep % | {fmt_num(dg['gt1_act_mhz']['mean'], 0)} / {fmt_num(dg['gt1_rc6_pct']['mean'], 1, '%')} | {fmt_num(dg['gt1_act_mhz']['p90'], 0)} / {fmt_num(dg['gt1_rc6_pct']['p90'], 1, '%')} |")
    lines.append(f"| Panel Self Refresh (PSR) Sleep % | {fmt_num(dg['psr_sleep_pct']['mean'], 1, '%')} | {fmt_num(dg['psr_sleep_pct']['p90'], 1, '%')} |")
    for label, key in [
        ("Package C-State PC2 (%)", "pkg_pc2"),
        ("Package C-State PC3 (%)", "pkg_pc3"),
        ("Package C-State PC6 (%)", "pkg_pc6"),
        ("Package C-State PC8 (%)", "pkg_pc8"),
        ("Package C-State PC10 (%)", "pkg_pc10"),
        ("**Package Deep Sleep PC8+PC10 (%)**", "pkg_pc8_plus_10"),
    ]:
        if cs[key]["n"] > 0:
            lines.append(f"| {label} | {fmt_num(cs[key]['mean'], 1, '%')} | {fmt_num(cs[key]['p90'], 1, '%')} |")
    lines.append(f"| Context switches/s / Interrupts/s | {fmt_num(cpu['ctxt_per_s']['mean'], 0)} / {fmt_num(cpu['intr_per_s']['mean'], 0)} | {fmt_num(cpu['ctxt_per_s']['p90'], 0)} / {fmt_num(cpu['intr_per_s']['p90'], 0)} |")
    lines.append("")

    lines.append("## Thermals, Fans, Storage & Network\n")
    lines.append(
        f"- **Fan 1:** mean `{fmt_num(tf['fan1_rpm']['mean'], 0, ' RPM')}` (max `{fmt_num(tf['fan1_rpm']['max'], 0, ' RPM')}`, active `{fmt_num(tf['fan1_on_pct'], 1, '%')}` of run)"
    )
    lines.append(
        f"- **Temps (mean / max):** Pkg `{fmt_num(tf['temp_pkg_c']['mean'], 1)}/{fmt_num(tf['temp_pkg_c']['max'], 1)} °C` · "
        f"EC `{fmt_num(tf['temp_ec_c']['mean'], 1)} °C` · NVMe `{fmt_num(tf['temp_nvme_c']['mean'], 1)} °C` · "
        f"RAM `{fmt_num(tf['temp_ram0_c']['mean'], 1)} °C` · Wi-Fi `{fmt_num(tf['temp_wifi_c']['mean'], 1)} °C`"
    )
    lines.append(
        f"- **NVMe:** read `{fmt_num(io['nvme_read_kb_s']['mean'], 1)} KB/s`, write `{fmt_num(io['nvme_write_kb_s']['mean'], 1)} KB/s`, busy `{fmt_num(io['nvme_busy_pct']['mean'], 2)}%`"
    )
    lines.append(
        f"- **Wi-Fi:** RX `{fmt_num(io['wifi_rx_kb_s']['mean'], 1)} KB/s`, TX `{fmt_num(io['wifi_tx_kb_s']['mean'], 1)} KB/s`"
    )
    lines.append("")

    lines.append("## Key PCIe Device Runtime PM Duty Cycle\n")
    lines.append("| Role | BDF | Driver | `power/control` | Mean Active % |")
    lines.append("| --- | --- | --- | --- | ---: |")
    for role, info in summary["runtime_pm_watched"].items():
        lines.append(
            f"| `{role}` | `{info['bdf']}` | `{info['driver']}` | `{info['control']}` | {fmt_num(info['active_pct_mean'], 1, '%')} |"
        )
    lines.append("")

    lines.append("## Top CPU Consumers (Whole Run)\n")
    lines.append("| Process | Total CPU Time (s) | Avg CPU (% of 1 core) |")
    lines.append("| --- | ---: | ---: |")
    for p in summary["top_cpu_processes"][:10]:
        lines.append(f"| `{p['comm']}` | {p['cpu_seconds']:.2f} | {p['avg_cpu_pct']:.2f}% |")
    lines.append("")

    lines.append("## Top Wakeup Sources (Voluntary Context Switches)\n")
    lines.append("| Process | Wakeups / sec | Total |")
    lines.append("| --- | ---: | ---: |")
    for p in summary["top_wakeup_processes"][:10]:
        lines.append(f"| `{p['comm']}` | {p['wakeups_per_s']:.1f} | {p['voluntary_ctxt_switches']} |")
    lines.append("")

    lines.append("## Top Hardware Interrupts (Whole Run)\n")
    lines.append("| IRQ | Interrupts / sec | Total |")
    lines.append("| --- | ---: | ---: |")
    for irq in summary["top_interrupts"][:10]:
        lines.append(f"| `{irq['irq']}` | {irq['per_s']:.1f} | {irq['total_count']} |")
    lines.append("")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Main Monitoring Loop
# ---------------------------------------------------------------------------

def main() -> int:
    parser = argparse.ArgumentParser(
        description="Read-only continuous multi-source power telemetry logger (powershock)."
    )
    parser.add_argument("--label", default="run", help="Short label for this run (e.g. baseline-yt-30pct)")
    parser.add_argument("--duration", default="30m", help="Run duration, e.g. 30m, 1800, 1h, 45s (0 = until Ctrl+C)")
    parser.add_argument("--interval", type=float, default=2.0, help="Sampling interval in seconds (default: 2.0)")
    parser.add_argument("--outdir", default=None, help="Parent log directory (default: ~/powershock/logs)")
    parser.add_argument("--notes", default="", help="Free-form notes (video URL/codec, browser, etc.)")
    parser.add_argument("--quiet", action="store_true", help="Suppress per-sample terminal status line (recommended on battery to avoid terminal redraws breaking PSR)")
    parser.add_argument("--no-procs", action="store_true", help="Skip per-PID /proc CPU & wakeup scanning (reduces monitor overhead)")
    parser.add_argument("--no-turbostat", action="store_true", help="Skip background turbostat process")
    parser.add_argument("--no-irqs", action="store_true", help="Skip /proc/interrupts scanning")
    parser.add_argument("--no-pci-pm", action="store_true", help="Skip per-sample PCIe/USB runtime PM scanning")
    parser.add_argument("--no-snapshots", action="store_true", help="Skip heavy start/end system snapshots (used by calibrate.py to measure pure steady-state overhead)")
    parser.add_argument("--minimal", action="store_true", help="Ultra-light mode: implies --quiet --no-procs --no-turbostat --no-irqs --no-pci-pm")
    args = parser.parse_args()

    if args.minimal:
        args.quiet = True
        args.no_procs = True
        args.no_turbostat = True
        args.no_irqs = True
        args.no_pci_pm = True

    collectors_cfg = {
        "quiet": bool(args.quiet),
        "procs": not args.no_procs,
        "turbostat": not args.no_turbostat,
        "irqs": not args.no_irqs,
        "pci_pm": not args.no_pci_pm,
        "minimal": bool(args.minimal),
    }

    if args.interval < 0.2:
        print("Error: --interval must be >= 0.2s.", file=sys.stderr)
        return 2

    duration_s = 0.0 if args.duration.strip() == "0" else parse_duration(args.duration)

    # Resolve output directory (handle sudo cleanly so default goes to invoking user's ~/powershock/logs)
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

    safe_label = re.sub(r"[^A-Za-z0-9._-]+", "-", args.label.strip()).strip("-") or "run"
    ts_slug = dt.datetime.now().strftime("%Y%m%d_%H%M%S")
    run_dir = log_root / f"{ts_slug}_{safe_label}"
    run_dir.mkdir(parents=True, exist_ok=True)

    # Discover hardware once
    bat_path = discover_battery()
    ac_path = discover_ac()
    drm_name, drm_path = discover_intel_drm_card()
    drm_idx = drm_name.replace("card", "") if drm_name else None
    bl_path = discover_backlight()
    clusters = discover_cpu_clusters()
    all_cpu_ids = sorted(cid for cids in clusters.values() for cid in cids)
    hwmons = discover_hwmons()
    rapl_domains = discover_rapl_domains()
    net_ifaces = discover_net_ifaces()
    nvme_disks = discover_nvme_disks()
    watched_pci = discover_watched_pci_devices()
    clk_tck = os.sysconf(os.sysconf_names["SC_CLK_TCK"])

    # Resolve hwmon paths once
    qc71_fan_hw = (hwmons.get("qc71_laptop.hwmon.fan") or [None])[0]
    qc71_pwm_hw = (hwmons.get("qc71_laptop.hwmon.pwm") or [None])[0]
    coretemp_hw = (hwmons.get("coretemp") or [None])[0]
    nvme_hw = (hwmons.get("nvme") or [None])[0]
    spd_hws = hwmons.get("spd5118") or []
    wifi_hw = (hwmons.get("iwlwifi_1") or [None])[0]
    acpitz_hw = (hwmons.get("acpitz") or [None])[0]
    pkg_tz = next(
        (t for t in Path("/sys/class/thermal").glob("thermal_zone*") if read_text(t / "type") == "x86_pkg_temp"),
        None,
    )

    # Start snapshot
    started_iso = dt.datetime.now().astimezone().isoformat()
    if args.no_snapshots:
        snap_start = {
            "timestamp_iso": started_iso,
            "is_root": os.geteuid() == 0,
            "power_profile": {"tuned_active_profile": read_text("/etc/tuned/active_profile")},
            "cpu": {"no_turbo": read_int("/sys/devices/system/cpu/intel_pstate/no_turbo")},
            "display_gpu": {},
            "battery": {},
        }
    else:
        snap_start = capture_snapshot(
            bat_path, ac_path, drm_name, drm_path, bl_path, clusters, rapl_domains, net_ifaces
        )
        (run_dir / "snapshot_start.json").write_text(json.dumps(snap_start, indent=2) + "\n", encoding="utf-8")

    # Pre-flight banner
    ac_now = read_int(ac_path / "online") if ac_path else None
    bl_pct_now = (snap_start.get("display_gpu") or {}).get("backlight_pct")
    kscreen_mode = ((snap_start.get("display_gpu") or {}).get("kscreen") or {}).get("active_mode")
    print(f"=== powershock powermon ===")
    print(f"Run dir    : {run_dir}")
    print(f"Duration   : {'unlimited (Ctrl+C)' if duration_s == 0 else f'{duration_s:.0f}s ({duration_s/60:.1f} min)'} @ {args.interval:.1f}s interval")
    print(f"Privileged : {'YES (RAPL + turbostat + PSR enabled)' if os.geteuid() == 0 else 'NO (run with sudo for RAPL/C-states/PSR)'}")
    print(f"Display    : {kscreen_mode or 'unknown mode'} | Backlight: {fmt_num(bl_pct_now, 1, '%')}")
    print(f"Profile    : tuned={snap_start['power_profile']['tuned_active_profile']} | EC={(snap_start.get('qc71_laptop') or {}).get('performance_mode')} | no_turbo={snap_start['cpu']['no_turbo']}")
    if ac_now == 1:
        print("WARNING    : AC adapter is PLUGGED IN! Unplug AC for true battery discharge measurements.")
    print("Press Ctrl+C at any time to stop cleanly and write the summary.\n")

    # Start background turbostat reader if root and enabled
    tstat = TurbostatReader(args.interval)
    if args.no_turbostat:
        tstat.error = "disabled via --no-turbostat"
        tstat_started = False
    else:
        tstat_started = tstat.start()
        if not tstat_started and not args.quiet:
            print(f"[info] turbostat disabled: {tstat.error}\n")

    # Graceful shutdown flag
    stop_event = threading.Event()

    def handle_signal(signum: int, _frame: Any) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    # Seed initial counter baselines
    t_start = time.monotonic()
    t_prev = t_start
    prev_proc_stat, prev_ctxt, prev_intr, _ = read_proc_stat()
    prev_cpuidle = read_cpuidle_times(all_cpu_ids)
    prev_rapl = {
        d["key"]: read_int(d["path"] / "energy_uj")
        for d in rapl_domains if d["readable"]
    }
    prev_rc6: dict[str, int | None] = {}
    if drm_path:
        for gt in ("gt0", "gt1"):
            prev_rc6[gt] = read_int(drm_path / "gt" / gt / "rc6_residency_ms")
    prev_psr = read_i915_psr(drm_idx)
    prev_disk = read_diskstats(nvme_disks)
    prev_net = read_net_dev(net_ifaces)
    prev_irqs = {} if args.no_irqs else read_interrupts()
    prev_procs = {} if args.no_procs else read_process_counters()
    prev_pci_act = (
        {}
        if args.no_pci_pm
        else {
            w["role"]: read_int(Path(w["path"]) / "power/runtime_active_time")
            for w in watched_pci
        }
    )

    samples: list[dict[str, Any]] = []
    proc_cpu_totals: dict[str, float] = defaultdict(float)
    proc_wakeup_totals: dict[str, int] = defaultdict(int)
    irq_totals: dict[str, int] = defaultdict(int)

    jsonl_path = run_dir / "samples.jsonl"
    csv_path = run_dir / "metrics.csv"

    next_tick = t_start + args.interval
    sample_idx = 0

    try:
        with open(jsonl_path, "w", encoding="utf-8") as jf, open(csv_path, "w", newline="", encoding="utf-8") as cf:
            csv_writer = csv.DictWriter(cf, fieldnames=CSV_COLUMNS)
            csv_writer.writeheader()

            while not stop_event.is_set():
                now = time.monotonic()
                sleep_for = next_tick - now
                if sleep_for > 0:
                    stop_event.wait(timeout=sleep_for)
                if stop_event.is_set():
                    break

                t_now = time.monotonic()
                dt_s = max(t_now - t_prev, 1e-6)
                elapsed_s = round(t_now - t_start, 3)
                ts_iso = dt.datetime.now().astimezone().isoformat(timespec="seconds")

                # 1. Battery & AC
                ac_online = read_int(ac_path / "online") if ac_path else None
                bat_status = read_text(bat_path / "status") if bat_path else None
                bat_cap = read_int(bat_path / "capacity") if bat_path else None
                bat_v_uv = read_int(bat_path / "voltage_now") if bat_path else None
                bat_i_ua = read_int(bat_path / "current_now") if bat_path else None
                bat_p_uw = read_int(bat_path / "power_now") if bat_path else None
                bat_c_uah = read_int(bat_path / "charge_now") if bat_path else None

                bat_v = bat_v_uv / 1e6 if bat_v_uv is not None else None
                bat_i = abs(bat_i_ua) / 1e6 if bat_i_ua is not None else None
                if bat_p_uw is not None:
                    bat_w = abs(bat_p_uw) / 1e6
                elif bat_v is not None and bat_i is not None:
                    bat_w = bat_v * bat_i
                else:
                    bat_w = None

                if bat_w is None:
                    bat_discharge_w = None
                elif bat_status == "Discharging":
                    bat_discharge_w = bat_w
                elif bat_status == "Charging":
                    bat_discharge_w = -bat_w
                else:
                    bat_discharge_w = 0.0

                # 2. RAPL deltas
                rapl_w: dict[str, float | None] = {}
                for d in rapl_domains:
                    if not d["readable"]:
                        continue
                    cur_uj = read_int(d["path"] / "energy_uj")
                    prev_uj = prev_rapl.get(d["key"])
                    if cur_uj is not None and prev_uj is not None:
                        delta_uj = cur_uj - prev_uj
                        if delta_uj < 0:
                            delta_uj += d["max_range_uj"]
                        w_val = delta_uj / (dt_s * 1e6)
                        if 0.0 <= w_val <= 300.0:
                            rapl_w[f"{d['key']}_w"] = round(w_val, 4)
                    prev_rapl[d["key"]] = cur_uj

                # 3. Turbostat latest
                ts_data = tstat.get_latest()

                # 4. Derived Rest-of-System power
                pkg_for_rest = rapl_w.get("package_w")
                if pkg_for_rest is None and ts_data:
                    pkg_for_rest = ts_data.get("PkgWatt")
                rest_of_sys = None
                if bat_discharge_w is not None and bat_discharge_w > 0 and pkg_for_rest is not None:
                    rest_of_sys = round(bat_discharge_w - pkg_for_rest, 4)

                # 5. CPU /proc/stat + per-cluster freq & cpuidle
                cur_proc_stat, cur_ctxt, cur_intr, procs_run = read_proc_stat()
                cur_cpuidle = read_cpuidle_times(all_cpu_ids)

                def cpu_util(key: str) -> tuple[float | None, float | None, float | None, float | None]:
                    a = prev_proc_stat.get(key)
                    b = cur_proc_stat.get(key)
                    if not a or not b or len(a) < 5 or len(b) < 5:
                        return None, None, None, None
                    deltas = [max(0, y - x) for x, y in zip(a, b)]
                    tot = sum(deltas)
                    if tot <= 0:
                        return 0.0, 0.0, 0.0, 0.0
                    idle = deltas[3] + deltas[4]
                    busy = (tot - idle) * 100.0 / tot
                    user = (deltas[0] + deltas[1]) * 100.0 / tot
                    sys_p = deltas[2] * 100.0 / tot
                    iowait = deltas[4] * 100.0 / tot
                    return round(busy, 2), round(user, 2), round(sys_p, 2), round(iowait, 2)

                cpu_tot, cpu_usr, cpu_sys, cpu_iow = cpu_util("cpu")
                ctxt_s = round(max(0, cur_ctxt - prev_ctxt) / dt_s, 1)
                intr_s = round(max(0, cur_intr - prev_intr) / dt_s, 1)

                cluster_metrics: dict[str, dict[str, Any]] = {}
                for cname, cids in clusters.items():
                    freqs = []
                    busys = []
                    idle_pcts: dict[str, list[float]] = defaultdict(list)
                    for cid in cids:
                        f_khz = read_int(f"/sys/devices/system/cpu/cpu{cid}/cpufreq/scaling_cur_freq")
                        if f_khz is not None:
                            freqs.append(f_khz / 1000.0)
                        b_pct, _, _, _ = cpu_util(f"cpu{cid}")
                        if b_pct is not None:
                            busys.append(b_pct)
                        p_st = prev_cpuidle.get(cid, {})
                        c_st = cur_cpuidle.get(cid, {})
                        for sname, cur_t in c_st.items():
                            if sname in p_st:
                                pct = min(100.0, max(0.0, (cur_t - p_st[sname]) / (dt_s * 1e4)))
                                idle_pcts[sname].append(pct)
                    cluster_metrics[cname] = {
                        "avg_mhz": round(statistics.fmean(freqs), 1) if freqs else None,
                        "max_mhz": round(max(freqs), 1) if freqs else None,
                        "busy_pct": round(statistics.fmean(busys), 2) if busys else None,
                        "cpuidle_pct": {k: round(statistics.fmean(v), 1) for k, v in idle_pcts.items() if v},
                    }

                prev_proc_stat, prev_ctxt, prev_intr = cur_proc_stat, cur_ctxt, cur_intr
                prev_cpuidle = cur_cpuidle

                # 6. GPU gt0 / gt1 & PSR
                gpu_info: dict[str, Any] = {}
                if drm_path:
                    for gt in ("gt0", "gt1"):
                        gt_dir = drm_path / "gt" / gt
                        if not gt_dir.exists():
                            continue
                        act_mhz = read_int(gt_dir / "rps_act_freq_mhz")
                        cur_mhz = read_int(gt_dir / "rps_cur_freq_mhz")
                        cur_rc6 = read_int(gt_dir / "rc6_residency_ms")
                        rc6_pct = None
                        if cur_rc6 is not None and prev_rc6.get(gt) is not None:
                            d_ms = cur_rc6 - prev_rc6[gt]  # type: ignore[operator]
                            if d_ms >= 0:
                                rc6_pct = round(min(100.0, (d_ms / (dt_s * 1000.0)) * 100.0), 2)
                        prev_rc6[gt] = cur_rc6
                        throt = read_int(gt_dir / "throttle_reason_status")
                        gpu_info[gt] = {
                            "act_freq_mhz": act_mhz,
                            "cur_freq_mhz": cur_mhz,
                            "rc6_pct": rc6_pct,
                            "throttled": throt,
                        }
                cur_psr = read_i915_psr(drm_idx)
                if cur_psr:
                    psr_sleep_pct = None
                    if (
                        prev_psr
                        and "perf_counter" in cur_psr
                        and "perf_counter" in prev_psr
                    ):
                        # i915 PSR perf counter ticks in 1 ms units on modern Intel GPUs
                        d_psr = cur_psr["perf_counter"] - prev_psr["perf_counter"]
                        if d_psr >= 0:
                            psr_sleep_pct = round(min(100.0, (d_psr / (dt_s * 1000.0)) * 100.0), 2)
                    cur_psr["psr_sleep_pct"] = psr_sleep_pct
                    gpu_info["psr"] = cur_psr
                prev_psr = cur_psr

                # 7. Display backlight
                bl_cur = read_int(bl_path / "actual_brightness") if bl_path else None
                bl_max = read_int(bl_path / "max_brightness") if bl_path else None
                bl_pct = round(bl_cur * 100.0 / bl_max, 2) if (bl_cur is not None and bl_max) else None

                # 8. Fans & temperatures
                def hw_temp(p: Path | None, fname: str = "temp1_input") -> float | None:
                    if not p:
                        return None
                    v = read_int(p / fname)
                    return round(v / 1000.0, 2) if v is not None else None

                cpu_temps: list[float] = []
                if coretemp_hw:
                    for tf in coretemp_hw.glob("temp*_input"):
                        v = read_int(tf)
                        if v is not None:
                            cpu_temps.append(v / 1000.0)

                thermals = {
                    "fan1_rpm": read_int(qc71_fan_hw / "fan1_input") if qc71_fan_hw else None,
                    "fan2_rpm": read_int(qc71_fan_hw / "fan2_input") if qc71_fan_hw else None,
                    "pwm1": read_int(qc71_pwm_hw / "pwm1") if qc71_pwm_hw else None,
                    "pwm2": read_int(qc71_pwm_hw / "pwm2") if qc71_pwm_hw else None,
                    "temp_pkg_c": hw_temp(pkg_tz, "temp") if pkg_tz else (round(cpu_temps[0], 2) if cpu_temps else None),
                    "temp_cpu_max_c": round(max(cpu_temps), 2) if cpu_temps else None,
                    "temp_ec_c": hw_temp(qc71_fan_hw, "temp1_input"),
                    "temp_nvme_c": hw_temp(nvme_hw, "temp1_input"),
                    "temp_ram0_c": hw_temp(spd_hws[0], "temp1_input") if len(spd_hws) >= 1 else None,
                    "temp_ram1_c": hw_temp(spd_hws[1], "temp1_input") if len(spd_hws) >= 2 else None,
                    "temp_wifi_c": hw_temp(wifi_hw, "temp1_input"),
                    "temp_acpitz_c": hw_temp(acpitz_hw, "temp1_input"),
                }

                # 9. NVMe I/O
                cur_disk = read_diskstats(nvme_disks)
                r_kb = w_kb = iops_tot = busy_ms = 0.0
                for dname, cur_t in cur_disk.items():
                    prev_t = prev_disk.get(dname)
                    if prev_t:
                        d_reads = max(0, cur_t[0] - prev_t[0])
                        d_rsec = max(0, cur_t[1] - prev_t[1])
                        d_writes = max(0, cur_t[2] - prev_t[2])
                        d_wsec = max(0, cur_t[3] - prev_t[3])
                        d_io_ms = max(0, cur_t[4] - prev_t[4])
                        r_kb += (d_rsec * 512.0) / (1024.0 * dt_s)
                        w_kb += (d_wsec * 512.0) / (1024.0 * dt_s)
                        iops_tot += (d_reads + d_writes) / dt_s
                        busy_ms += d_io_ms
                prev_disk = cur_disk
                nvme_info = {
                    "read_kb_s": round(r_kb, 2),
                    "write_kb_s": round(w_kb, 2),
                    "iops": round(iops_tot, 1),
                    "busy_pct": round(min(100.0, (busy_ms / (dt_s * 1000.0)) * 100.0), 2),
                }

                # 10. Network
                cur_net = read_net_dev(net_ifaces)
                net_info: dict[str, float] = {
                    "wifi_rx_kb_s": 0.0, "wifi_tx_kb_s": 0.0,
                    "eth_rx_kb_s": 0.0, "eth_tx_kb_s": 0.0,
                }
                for ifname, kind in net_ifaces.items():
                    if ifname in cur_net and ifname in prev_net:
                        drx = max(0, cur_net[ifname][0] - prev_net[ifname][0]) / (1024.0 * dt_s)
                        dtx = max(0, cur_net[ifname][2] - prev_net[ifname][2]) / (1024.0 * dt_s)
                        prefix = "wifi" if kind == "wifi" else "eth"
                        net_info[f"{prefix}_rx_kb_s"] = round(net_info[f"{prefix}_rx_kb_s"] + drx, 2)
                        net_info[f"{prefix}_tx_kb_s"] = round(net_info[f"{prefix}_tx_kb_s"] + dtx, 2)
                prev_net = cur_net

                # 11. Audio
                audio_info = read_audio_status()

                # 12. PCIe & USB Runtime PM
                pci_act_cnt = pci_susp_cnt = None
                usb_act_cnt = usb_susp_cnt = None
                watched_pm: dict[str, dict[str, Any]] = {}
                if not args.no_pci_pm:
                    pci_act_cnt = pci_susp_cnt = 0
                    for pdev in Path("/sys/bus/pci/devices").glob("*"):
                        st = read_text(pdev / "power/runtime_status")
                        if st == "active":
                            pci_act_cnt += 1
                        elif st == "suspended":
                            pci_susp_cnt += 1
                    usb_act_cnt = usb_susp_cnt = 0
                    for udev in Path("/sys/bus/usb/devices").glob("[0-9]*-[0-9]*"):
                        if not (udev / "product").exists():
                            continue
                        st = read_text(udev / "power/runtime_status")
                        if st == "active":
                            usb_act_cnt += 1
                        elif st == "suspended":
                            usb_susp_cnt += 1

                    for w in watched_pci:
                        p = Path(w["path"])
                        cur_act_ms = read_int(p / "power/runtime_active_time")
                        prev_act_ms = prev_pci_act.get(w["role"])
                        act_pct = None
                        if cur_act_ms is not None and prev_act_ms is not None:
                            d_act = max(0, cur_act_ms - prev_act_ms)
                            act_pct = round(min(100.0, (d_act / (dt_s * 1000.0)) * 100.0), 1)
                        prev_pci_act[w["role"]] = cur_act_ms
                        watched_pm[w["role"]] = {
                            "bdf": w["bdf"],
                            "driver": w["driver"],
                            "control": read_text(p / "power/control"),
                            "status": read_text(p / "power/runtime_status"),
                            "active_pct": act_pct,
                        }

                # 13. Top processes & IRQs (tag self clearly)
                top_procs_sample: list[dict[str, Any]] = []
                top_wakes_sample: list[dict[str, Any]] = []
                if not args.no_procs:
                    my_pid = os.getpid()
                    cur_procs = read_process_counters()
                    comm_cpu_interval: dict[str, float] = defaultdict(float)
                    comm_wake_interval: dict[str, int] = defaultdict(int)
                    for pid, (comm, jiff, v_ctxt) in cur_procs.items():
                        prev_p = prev_procs.get(pid)
                        if prev_p and prev_p[0] == comm:
                            label_comm = "powermon (self)" if pid == my_pid else comm
                            dj = max(0, jiff - prev_p[1])
                            dw = max(0, v_ctxt - prev_p[2])
                            if dj > 0:
                                sec = dj / clk_tck
                                comm_cpu_interval[label_comm] += sec
                                proc_cpu_totals[label_comm] += sec
                            if dw > 0:
                                comm_wake_interval[label_comm] += dw
                                proc_wakeup_totals[label_comm] += dw
                    prev_procs = cur_procs

                    top_procs_sample = [
                        {"comm": c, "cpu_pct": round((sec / dt_s) * 100.0, 2)}
                        for c, sec in sorted(comm_cpu_interval.items(), key=lambda kv: kv[1], reverse=True)[:5]
                    ]
                    top_wakes_sample = [
                        {"comm": c, "wakeups_per_s": round(cnt / dt_s, 1)}
                        for c, cnt in sorted(comm_wake_interval.items(), key=lambda kv: kv[1], reverse=True)[:5]
                    ]

                top_irqs_sample: list[dict[str, Any]] = []
                if not args.no_irqs:
                    cur_irqs = read_interrupts()
                    irq_deltas: list[tuple[str, int]] = []
                    for label, cnt in cur_irqs.items():
                        prev_c = prev_irqs.get(label)
                        if prev_c is not None:
                            d_cnt = max(0, cnt - prev_c)
                            if d_cnt > 0:
                                irq_deltas.append((label, d_cnt))
                                irq_totals[label] += d_cnt
                    prev_irqs = cur_irqs
                    irq_deltas.sort(key=lambda kv: kv[1], reverse=True)
                    top_irqs_sample = [
                        {"irq": lbl, "per_s": round(c / dt_s, 1)} for lbl, c in irq_deltas[:5]
                    ]

                sample = {
                    "sample": sample_idx,
                    "elapsed_s": elapsed_s,
                    "dt_s": round(dt_s, 3),
                    "timestamp": ts_iso,
                    "battery": {
                        "ac_online": ac_online,
                        "status": bat_status,
                        "capacity_pct": bat_cap,
                        "voltage_v": safe_round(bat_v, 3),
                        "current_a": safe_round(bat_i, 3),
                        "power_w": safe_round(bat_w, 3),
                        "discharge_w": safe_round(bat_discharge_w, 3),
                        "charge_mah": safe_round(bat_c_uah / 1e3, 1) if bat_c_uah is not None else None,
                    },
                    "rapl": rapl_w,
                    "turbostat": ts_data,
                    "derived": {"rest_of_system_w": rest_of_sys},
                    "cpu": {
                        "total_pct": cpu_tot,
                        "user_pct": cpu_usr,
                        "sys_pct": cpu_sys,
                        "iowait_pct": cpu_iow,
                        "ctxt_per_s": ctxt_s,
                        "intr_per_s": intr_s,
                        "procs_running": procs_run,
                        "no_turbo": read_int("/sys/devices/system/cpu/intel_pstate/no_turbo"),
                        "epp": read_text("/sys/devices/system/cpu/cpu0/cpufreq/energy_performance_preference"),
                        "clusters": cluster_metrics,
                    },
                    "ec": {
                        "performance_mode": read_int("/sys/devices/platform/qc71_laptop/performance_mode"),
                        "silent_mode": read_int("/sys/devices/platform/qc71_laptop/silent_mode"),
                    },
                    "gpu": gpu_info,
                    "display": {"backlight_raw": bl_cur, "backlight_pct": bl_pct},
                    "thermals": thermals,
                    "nvme": nvme_info,
                    "network": net_info,
                    "audio": audio_info,
                    "runtime_pm": {
                        "pci_active": pci_act_cnt,
                        "pci_suspended": pci_susp_cnt,
                        "usb_active": usb_act_cnt,
                        "usb_suspended": usb_susp_cnt,
                        "watched": watched_pm,
                    },
                    "top_cpu_processes": top_procs_sample,
                    "top_wakeup_processes": top_wakes_sample,
                    "top_interrupts": top_irqs_sample,
                }

                samples.append(sample)
                jf.write(json.dumps(sample, separators=(",", ":")) + "\n")
                jf.flush()
                csv_writer.writerow(flatten_for_csv(sample))
                cf.flush()

                if not args.quiet:
                    mm, ss = divmod(int(elapsed_s), 60)
                    tot_str = f"/{int(duration_s)//60:02d}:{int(duration_s)%60:02d}" if duration_s > 0 else ""
                    bat_tag = (
                        f"{bat_discharge_w:.2f}W"
                        if (bat_discharge_w is not None and bat_discharge_w >= 0)
                        else (f"CHG {bat_w:.1f}W" if bat_w is not None else "—")
                    )
                    pkg_str = f"{pkg_for_rest:.2f}W" if pkg_for_rest is not None else "—"
                    rest_str = f"{rest_of_sys:.2f}W" if rest_of_sys is not None else "—"
                    pc810 = None
                    if ts_data and any(k in ts_data for k in ("Pkg%pc8", "Pk%pc10", "Pkg%pc10")):
                        pc810 = ts_data.get("Pkg%pc8", 0.0) + ts_data.get("Pk%pc10", ts_data.get("Pkg%pc10", 0.0))
                    gt0_rc6 = (gpu_info.get("gt0") or {}).get("rc6_pct")
                    gt1_rc6 = (gpu_info.get("gt1") or {}).get("rc6_pct")
                    print(
                        f"[{mm:02d}:{ss:02d}{tot_str}] "
                        f"BAT:{bat_tag} ({bat_cap}%) | Pkg:{pkg_str} Rest:{rest_str} | "
                        f"BL:{fmt_num(bl_pct, 0, '%')} | CPU:{fmt_num(cpu_tot, 1, '%')} | "
                        f"PC8+10:{fmt_num(pc810, 0, '%')} | "
                        f"gt0RC6:{fmt_num(gt0_rc6, 0, '%')} gt1RC6:{fmt_num(gt1_rc6, 0, '%')} | "
                        f"Fan:{thermals['fan1_rpm'] or 0}rpm {fmt_num(thermals['temp_pkg_c'], 0, 'C')}",
                        flush=True,
                    )

                sample_idx += 1
                t_prev = t_now
                next_tick += args.interval
                if next_tick < t_now:
                    next_tick = t_now + args.interval

                if duration_s > 0 and (t_now - t_start) >= duration_s:
                    break
    finally:
        tstat.stop()

    # End snapshot & summary
    if args.no_snapshots:
        snap_end = {"timestamp_iso": dt.datetime.now().astimezone().isoformat(), "battery": {}}
    else:
        snap_end = capture_snapshot(
            bat_path, ac_path, drm_name, drm_path, bl_path, clusters, rapl_domains, net_ifaces
        )
        (run_dir / "snapshot_end.json").write_text(json.dumps(snap_end, indent=2) + "\n", encoding="utf-8")

    meta = {
        "label": safe_label,
        "notes": args.notes,
        "started_iso": started_iso,
        "ended_iso": snap_end["timestamp_iso"],
        "interval_s": args.interval,
        "target_duration_s": duration_s,
        "is_root": os.geteuid() == 0,
        "collectors": collectors_cfg,
        "run_dir": str(run_dir),
    }
    summary = build_summary(
        meta, snap_start, snap_end, samples, proc_cpu_totals, proc_wakeup_totals, irq_totals
    )
    (run_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    summary_md = render_summary_markdown(summary, snap_start)
    (run_dir / "summary.md").write_text(summary_md, encoding="utf-8")

    chown_recursive_to_sudo_user(run_dir)

    print(f"\n=== Run complete ({len(samples)} samples) ===")
    print(f"Summary saved to: {run_dir / 'summary.md'}")
    ba = summary["battery_accounting"]
    pw = summary["power_w"]
    if pw["battery_discharge"]["mean"] is not None:
        print(
            f"Mean discharge: {pw['battery_discharge']['mean']:.2f} W "
            f"(Coulomb avg: {fmt_num(ba['coulomb_avg_w'], 2, ' W')}) -> "
            f"Projected runtime: {fmt_num(ba['projected_hours_from_mean_w'], 2, ' h')}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
