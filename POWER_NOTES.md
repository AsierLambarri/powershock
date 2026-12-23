# Hardware Audit & Power Analysis Notes

## Guiding Principle: Fix Leaks, Don't Cripple Performance

The goal of `powershock` is **not** to choke the CPU (`no_turbo=1`), kill responsiveness, or degrade user experience with aggressive power-saver throttling. Instead, we aim to:
1. **Eliminate genuine power leaks** where idle/unplugged hardware refuses to sleep (e.g., unplugged Ethernet/SD card controllers staying permanently active, PCIe ASPM disabled, Intel SoC blocked from `PC8`/`PC10`).
2. **Use event-driven wake/sleep as designed** — unused ports/devices drop to low power when idle and wake immediately (~0 perceived latency) on plug-in or demand, returning to sleep once disconnected.
3. **Prefer zero-downside efficiency wins** — Package C8/C10 deep sleep (microsecond wake to full 5.1 GHz turbo), hardware video decode (VA-API on `gt1` instead of CPU), and Panel Self Refresh (PSR) — keeping full performance and snappiness intact.

---

Target system audited on **2026-12-22** (no system power configs modified yet):
- **Machine:** Slimbook Executive 14 (`Executive-14-UC2`, BIOS `N.1.17GOS11`, EC `1.20`)
- **OS / Kernel:** Fedora Linux 45 (KDE Plasma 6.8.4 Wayland) · Linux `7.3.9-300.fc45.x86_64`
- **Reference laptop:** LG Gram 13Z990 (2019 · Core i5-8265U · 72 Wh battery new · 13.3″ 1080p 60 Hz IPS)

---

## 1. Slimbook Executive 14 vs. LG Gram 13Z990

| Subsystem | Slimbook Executive 14 (UC2) | LG Gram 13Z990 (2019) |
| --- | --- | --- |
| **Battery (new)** | **99.1 Wh** (`6400 mAh @ 15.48 V`, 0 cycles) — **+37.5% larger** | **72 Wh** (`~9450 mAh @ 7.7 V`, 4-cell) |
| **CPU** | Intel Core Ultra 7 255H (Arrow Lake-H, TSMC 3nm) | Intel Core i5-8265U (Whiskey Lake-U, 14nm) |
| **Core Layout** | 16C / 16T: **6 P-cores** (`cpu0-5`, base 2.0 GHz / 5.1 turbo) + **8 E-cores** (`cpu6-13`, base 1.4 / 4.4) + **2 LP E-cores** (`cpu14-15`, base 0.7 / 2.5, SoC tile) | 4C / 8T (up to 3.9 GHz) |
| **CPU TDP** | 28 W base / up to 115 W max turbo | 15 W base / ~25 W turbo |
| **GPU** | Intel Arc Pro 130T/140T iGPU only (**no discrete GPU**) | Intel UHD Graphics 620 iGPU |
| **Display Panel** | 14.0″ **CSOT `MNE007ZA3-2`** (`CSW1431`), IPS-type LTPS/Oxide LCD, **matte** | 13.3″ IPS LCD, typically glossy |
| **Resolution / Area** | **2880 × 1800** (16:10, ~243 PPI, 5.18M px = **2.5×** pixels; 301×188 mm = **~14% larger**) | 1920 × 1080 (16:9, ~166 PPI, 2.07M px) |
| **Refresh Rate** | **60 Hz / 120 Hz** (EDID VRR range `30–120 Hz`) | 60 Hz only |
| **Brightness / Contrast** | 400 nits typ. / up to ~500 nits tested, ~1350–1500:1, 100% sRGB, 10-bit (8-bit+FRC) | ~300–315 nits, ~1000–1100:1, ~95–97% sRGB |

### Power Budget Math
- If the LG Gram 13Z990 draws **~4.5–6 W** in light use on a 72 Wh battery, that yields **12–16 hours** new.
- Because the Slimbook carries **99.1 Wh (+27 Wh headroom)**, matching **13–16 hours** only requires getting light-use average draw down to **~6–7.5 W** (and **~5.5–6 W** pushes past 16 hours).

---

## 2. Current Stock State Audited Before Any Changes

### Power Management Stack
- **Active daemon:** Fedora's `tuned` (`2.29.0`) + `tuned-ppd` integrated with KDE PowerDevil (`6.8.4`) + `thermald` (`2.5.13`).
- **Slimbook kernel/CLI stack:** `akmod-slimbook-qc71` (`qc71_laptop`) + `libslimbook1` (`slimbookctl`). `slimbook-service` was already removed (see `~/bioshock/SYSTEM_NOTES.md`).
- **Observed `tuned` profile during audit:** `powersave` (KDE *Power Saver*):
  - `scaling_driver=intel_pstate`, `scaling_governor=powersave`, `energy_performance_preference=power`
  - `no_turbo=1` (`boost=0`), `hwp_dynamic_boost=0`
  - `panel_power_savings=3`, `snd_hda_intel` `power_save=10`
  - `vm.dirty_writeback_centisecs=1500`, `kernel.nmi_watchdog=0`

### Graphics & Video Decode (`i915` vs. `xe`, VA-API)
- **Active DRM driver:** `i915` (module `xe` is loaded with 0 users).
- **Two GPU tiles exposed under `/sys/class/drm/card1/gt/`:**
  - `gt0` — Render/Compute (`800–2250 MHz`, RC6 counter available)
  - `gt1` — **Media / Video Decode tile** (`100–1300 MHz`, RC6 counter available). Watching `gt1` frequency & RC6 residency during YouTube runs proves whether hardware video decode is actually used.
- **VA-API (`vainfo` audit):**
  - Loaded `/usr/lib64/dri/iHD_drv_video.so` (`libva-intel-media-driver-26.3.5`, Fedora free build).
  - **Supported in HW:** `VP8`, `VP9` (Profiles 0–3), `AV1` (Profile 0), `MPEG2`, `JPEG`.
  - **NOT supported in Fedora free build:** `H.264` and `HEVC` (would require RPM Fusion `intel-media-driver` if needed for H.264/HEVC sites; YouTube primarily serves AV1/VP9, which *are* supported if the browser uses VA-API).

---

## 3. Suspected Power Leaks & Tuning Hypotheses (To Verify Against Baseline)

Do **not** blindly apply these until baseline runs confirm their real-world impact!

### A. Display Subsystem (estimated ~2–4 W leverage)
1. **120 Hz vs. 60 Hz:** Running `2880×1800 @ 120 Hz` typically adds ~1–2 W over `60 Hz` on Wayland (panel + display engine + memory clocks). Note: `~/bioshock/bioshock.conf` already targets `60 Hz` as default; AC/battery auto-switching (`120 Hz` on AC ↔ `60 Hz` on battery) is an easy follow-up.
2. **Backlight curve (30% vs. 65% vs. 100%):** Measured directly by the three baseline runs! At `30%` (`intel_backlight` ~57600/192000), brightness is roughly ~150 nits (comparable to ~50% on the LG Gram's 300-nit screen).
3. **Panel Self Refresh (PSR1/PSR2):** Needs verification via `/sys/kernel/debug/dri/1/i915_psr_status` (requires root). If PSR isn't activating or is disabled, static desktop/reading scenes waste 0.5–2 W.
4. **Native resolution:** Keep `2880×1800` with KDE scaling; lowering resolution does not meaningfully cut LCD panel power.
5. **Keyboard backlight:** Ensure 0% on battery (~0.5–1 W saved).

### B. CPU, `qc71_laptop` EC, & Arrow Lake-H Turbo vs. RAPL
1. **Disconnected EC profile:** `qc71_laptop` does **not** expose `/sys/firmware/acpi/platform_profile`, so `tuned`'s `[acpi] platform_profile=low-power|quiet` silently does nothing. During the audit (even in KDE Power Saver):
   - `/sys/devices/platform/qc71_laptop/performance_mode` remained **`2`** (`balanced`), `silent_mode=0`, fan spinning at ~2,000 RPM.
   - RAPL package limits (`intel-rapl:0`) stayed wide open at **90 W / 90 W** (`custom_tdp: 0 0 0`).
   - `slimbook.h` defines `performance_mode`: `1` = Silent / Energy Saver, `2` = Balanced, `3` = Performance, plus `custom_tdp` (`PL1 PL2 PL4`) controllable via `qc71_laptop` / `slimbookctl set-custom-tdp`.
2. **`no_turbo=1` trade-off on Arrow Lake-H:**
   - `tuned`'s stock `powersave` sets `boost=0` (`no_turbo=1`), clamping **LP E-cores (`cpu14-15`) to 700 MHz**, E-cores (`cpu6-13`) to 1.4 GHz, and P-cores (`cpu0-5`) to 2.0 GHz.
   - Because LP E-cores reside on the **SoC tile** (allowing the main Compute Tile to stay power-gated for light workloads), clamping them at 700 MHz might hurt race-to-idle or spill work onto P-cores.
   - **Experiment after baseline:** Compare stock `no_turbo=1` vs. `boost=1` + `epp=power` + strict RAPL/EC cap (`PL1=12–15 W`, `PL2=20–25 W`).

### C. Hidden PCIe & Radio Power Leaks Caught in Initial Audit (potentially ~2–4 W idle!)
1. **Motorcomm YT6801 Gigabit Ethernet (`0000:2c:00.0`, `dwmac-motorcomm`) — Top Suspect:**
   - Even with link `down` (no cable connected): `power/control=on` (stuck `active`), `l1_aspm=0`, `l1_2_aspm=0`, and parent root port `0000:00:1c.5` is also `control=on`, `active`.
   - Known on Tongfang/Slimbook/TUXEDO Intel laptops to block deep Package C-states (`PC8`/`PC10`), leaking 2–4 W continuously. Baseline `turbostat` Package C-state numbers will immediately tell us if `PC8`/`PC10` is blocked!
2. **Other PCIe devices stuck `control=on` + ASPM `[default]`:**
   - `0000:2d:00.0` Genesys Logic `GL9767` SD card reader (`sdhci-pci`): `control=on`, `active` (supports L1/L1.2).
   - `0000:01:00.0` Kingston NV3 NVMe (`nvme`): `control=on`, `active` (APST `default_ps_max_latency_us=100000` is enabled, L1/L1.2 supported).
   - `/sys/module/pcie_aspm/parameters/policy` is currently `[default]` (not `powersupersave`).
3. **Intel Wi-Fi (`0000:00:14.3`, `iwlwifi` / `iwlmvm`):**
   - `iwlwifi/parameters/power_save=N`, `power_level=0`, `uapsd_disable=3`, `iwlmvm/parameters/power_scheme=2` (balanced, vs. `3` low-power), PCI `control=on`.
4. **Already clean (no action expected):**
   - Audio (`snd_hda_intel`): `auto`, `suspended` (`power_save=10`).
   - USB webcam & internal hubs (`3-3`, `3-5`, `4-2`): `auto`, `suspended`.
   - NPU (`0000:00:0b.0`), Thunderbolt (`0000:00:0d.2`), xHCI (`0000:00:0d.0`, `0000:00:14.0`), I2C (`00:15.*`), MEI (`00:16.0`), SMBus (`00:1f.4`): all `auto`, `suspended`.
   - Bluetooth (`hci0`): soft-blocked.

---

## 4. Confirmed Findings from Calibration & `turbostat` (2026-12-23)

Measured on battery at **30% brightness**, stock `tuned=balanced-battery` (`EC=2`, `no_turbo=0`), idle desktop (`0.14%` CPU busy):

- **Total idle wall draw (`BAT0`):** **`9.11 W`** (~10.9 h sitting completely idle on 99.1 Wh).
  - **CPU Cores (`CorWatt`):** `0.71–0.76 W` — healthy (`C3ACPI = 98.9%`, `CPU%c6 = 57%`, `c7 = 37%`).
  - **Intel Arc iGPU (`GFXWatt`):** `0.0005 W` — healthy (`gt0 RC6 = 99.95%`, `gt1 RC6 = 100.0%`).
  - **Intel SoC / Uncore (`Pkg − Cor − GFX`):** **`3.51 W`** — **PROVEN LEAK #1.** `turbostat` confirmed `Pkg%pc2 = 63.83%`, **`Pkg%pc3 = Pkg%pc6 = Pkg%pc8 = Pk%pc10 = 0.00%`**, `CPU%LPI = SYS%LPI = 0.00%`, and **`UncMHz = 1500 MHz`**.
  - **Rest-of-System (`BAT0 − Pkg`):** **`4.88 W`** — 30% display backlight/panel + DDR5 (likely blocked from deep self-refresh by `PC2`) + un-suspended PCIe devices + fan + VR losses.
- **Monitor self-overhead (`full_cal`, 45s blocks, ABBA interleaved):**
  - `rapl_core_w` frequency fit: **`36.3 mJ/sample`**, $P_{\text{const}} = +1.3\text{ mW}$, $R^2 = 0.991$.
  - At `--interval 2 --quiet`: **`+18.9 mW`** CPU core, **`+1.2 mW`** iGPU, **`~57 mW`** wall (~0.6% of total draw). At `--interval 5 --quiet`: `< 50 mW` (below noise floor).
  - Component split at 2s (`rapl_core_w`): minimal floor `+10.5 mW`, `/proc/<pid>` scanner `+8.6 mW`, `turbostat` `+1.6 mW`.
