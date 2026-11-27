# emublog2mlv

Convert **ECU Master EMU Black** `.emublog` binary logs into a format
[MegaLogViewer HD](https://www.efianalytics.com/MegaLogViewer/) can open —
a MegaSquirt `.msl` (tab-delimited) or plain `.csv`.

[![CI](https://github.com/zazzn/emublog2mlv/actions/workflows/ci.yml/badge.svg)](https://github.com/zazzn/emublog2mlv/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/zazzn/emublog2mlv)](https://github.com/zazzn/emublog2mlv/releases)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)

The EMU Client stores logs in an undocumented gzip-compressed binary format that
only its own software can open. This tool decodes that format directly, so you
can analyse EMU logs in MegaLogViewer HD (overlay channels, histograms, VE/AFR
analysis) instead of being locked into the EMU Client viewer.

---

## Three ways to use it

### 1. Standalone apps (no Python needed) — easiest

Download from the [**Releases**](https://github.com/zazzn/emublog2mlv/releases) page:

- **`emublog2mlv-gui.exe`** — double-click for a simple window: add one or many
  logs (or a whole folder), choose `.msl`/`.csv`, set the output folder or a
  custom name for a single file, then **Convert**. Best for batch/mass conversion.
- **`emublog2mlv.exe`** — command-line version. Drag a log onto it, or:

  ```bat
  emublog2mlv.exe yourlog.emublog       REM -> yourlog.msl
  emublog2mlv.exe *.emublog              REM batch convert
  ```

Open the resulting `.msl` in MegaLogViewer HD.

### 2. Python package (CLI + library)

```bash
pip install git+https://github.com/zazzn/emublog2mlv
```

```bash
emublog2mlv yourlog.emublog              # -> yourlog.msl
emublog2mlv yourlog.emublog --csv        # -> yourlog.csv
emublog2mlv *.emublog                     # batch convert
emublog2mlv yourlog.emublog --summary     # print channel ranges as JSON (no file written)
```

As a library:

```python
from emublog2mlv import convert, summarize
convert("yourlog.emublog", fmt="msl")     # returns stats dict
summarize("yourlog.emublog")              # per-channel min/max/mean
```

### 3. MCP server (let an AI use it as a tool)

`emublog2mlv` ships an [MCP](https://modelcontextprotocol.io) server so an AI
assistant (Claude Desktop / Claude Code, etc.) can convert and inspect logs for
you.

```bash
pip install "emublog2mlv[mcp] @ git+https://github.com/zazzn/emublog2mlv"
claude mcp add emublog2mlv -- emublog2mlv-mcp
```

Tools exposed:

| Tool | What it does |
|------|--------------|
| `convert_emublog(input_path, output_format="msl", output_path=None)` | Convert a log; returns stats |
| `emublog_summary(input_path)` | Per-channel min/max/mean/first/last (no file written) |
| `list_channels()` | The decoded channel map (offsets/scales) |
| `read_tune(tune_path, tables=None)` | VE / ignition / lambda tables + limiter settings from an `.emub` |
| `lambda_by_cell(log_path, tune_path=None, ...)` | Measured vs target lambda per RPM x MAP cell, filtered |
| `suggest_ve(log_path, tune_path, ...)` | Suggested `veTable` values from the log |
| `find_knock(log_path)` | Knock events with ignition retard (vs table), CEL and cylinders |
| `find_cel(log_path)` | Check-engine spans with decoded bits |
| `check_trigger(log_path)` | Sync losses, ECU restarts while running, lost/extra teeth (cam edge on the wrong tooth), cam-edge tooth per RPM band, RPM spikes / saw-tooth |
| `check_warmup(log_path, clt_step=5)` | Idle per CLT band: RPM vs target, lambda vs target, warm-up enrichment, idle ignition correction |
| `find_starts(log_path)` | Each start (incl. ECU restarts while running): cranking time, sync, afterstart, wideband ready, stall / key-off / ECU reset |
| `find_limiter(log_path, tune_path=None)` | Rev-limiter spans: tune limits per sample (main + enabled CLT/oil-temp protections) + RPM-plateau fallback (lambda there is unreliable) |

Then just ask: *"Convert C:\logs\drive.emublog and tell me where lambda goes lean."*

### 4. Tuning analysis (library)

```python
from emublog2mlv import analysis

cells = analysis.lambda_table("drive.emublog", tune_path="tune.emub")
ve    = analysis.ve_corrections("drive.emublog", "tune.emub", min_samples=20)
knock = analysis.knock_events("drive.emublog")
lim   = analysis.limiter_events("drive.emublog", "tune.emub")
trig  = analysis.trigger_check("drive.emublog")
cel   = analysis.cel_events("drive.emublog")
warm  = analysis.warmup_idle("idle.emublog")
st    = analysis.starts("idle.emublog")
```

`lambda_table` drops samples that would mislead: engine off, CLT < 60 °C,
overrun fuel cut and ±0.5 s around it, wideband outside 0.5–1.85, accel
enrichment, rev-limiter spans and the wideband warm-up or a frozen wideband (lambda stuck at
1.008, or at any value for ≥ 5 s while RPM / MAP move); lambda is read 0.1 s later than the target
to cover the wideband lag. Every threshold can be overridden via `filters=`.
`filter_stats` reports how many samples each filter removed.

---

## Output

A `.msl` file has a name row, a units row, then one row per 25 Hz sample, with a
`Time` column in seconds. **Time is anchored to the device's frameStamp clock**,
so it stays accurate even though the real sample rate (~25.18 Hz) jitters — a
naïve `index / 25` drifts ~0.7% over a few minutes.

### Decoded channels

41 measured channels plus 2 derived (`AFR`, `AFRTarget` = λ × 14.7), verified
on EMU Black V2 firmware **2.169** and **2.176**.

Engine and fuel / ignition:
`RPM`, `MAP`, `TPS`, `VE`, `IgnitionAngle`, `IgnFromTable`, `InjectorsPW`,
`InjectorsDC`, `InjCalTime`, `ShortTermTrim`, `Lambda`, `LambdaTarget`, `IAT`,
`ChargeTemp`, `CLT`, `OilTemp`, `OilPressure`, `FuelPressure`, `IATCorrection`,
`Ethanol`, `AirFlow`, `CAM1valveDC`, `AccelEnrichment`, `AccelEnrichmentPW`,
`BatteryVoltage`, `BoostTarget`, `BoostDC`, `BoostDCFromTable`, `IdleTarget`,
`FCustomCorrActive`.

Knock: `KnockSensor`, `KnockLevel`, `KnockEngineNoise`, `KnockIgnEvent`
(bitmask of the cylinders that knocked). The retard itself is not a separate
channel in the log; the analysis takes it as `IgnFromTable − IgnitionAngle`.

Added in 1.5.0 (fw 2.176, each matched to an EMU CSV export on all 34 554 rows):

| Channel | Where | Meaning |
|---------|-------|---------|
| `CamSyncTooth` | u8 @ 91 | Crank tooth on which the cam edge was seen. Steady (±1) on a healthy trigger; jumps to "wrong" teeth on lost / extra teeth |
| `TriggerSyncStatus` | bits 0–1 of byte 219 | 0 none, 1 partial, 2 full sync |
| `ECUState` | bits 2–4 of byte 219 | 1 key on / stopped, 2 cranking, 3 afterstart, 4 running (meaning inferred) |
| `AfterstartEnrich` | u8 @ 33 | Afterstart enrichment, % (100 = none) |
| `WarmupEnrich` | u8 @ 14 | Warm-up enrichment, % (100 = none) |
| `FWarmupCorrActive` | bit 0 of byte 215 | Warm-up correction active flag |
| `CheckEngineCode` | u8 @ 141 | Check-engine bitmask; 0x80 = knock (inferred) |

Notes:
- **fw 2.176 lambda:** `Lambda` is a single byte @ 43 (×1/128). Byte 44 is a
  different channel: always 0 on 2.169, non-zero on 2.176, so reading lambda as
  u16 adds garbage on 2.176.
- **Wideband warm-up:** for ~25–40 s after every start (and after an ECU
  restart) the ECU logs lambda as 1.008 (raw 129/128). The analysis drops it.
- **Log gaps:** the ECU stops logging at key-off. Right after logging resumes
  it writes ~1 s of linear ramps (RPM +200 per row etc.). These are not real
  samples; `trigger_check` skips them.
- `OilTemp` never exceeds 85 °C in the sample logs, probably the end of the
  sensor calibration table. `FuelPressure` reads 0 without a sensor.

Still unmapped (each needs a log that exercises it): decel enrichment,
boost PID correction (closed-loop boost), idle valve DC, dwell, BARO, gear,
vehicle speed, AFR2/Lambda2, engine power/torque. EGT is omitted (no EGT
sensor on the sample car). See [Contributing](#contributing-add-a-channel).

---

## How the format was reverse-engineered

ECU Master does not publish the `.emublog` layout. It was recovered by
correlation:

1. The file is **gzip-compressed**. Decompressed, it is a **12-byte header**
   followed by fixed **308-byte records**, one per sample
   (`records = (size − 12) / 308`).
2. Export the *same* drive from EMU Client to CSV (it caps at 13 channels per
   export, so several exports are taken). These CSVs are **row-aligned** to the
   binary (sample *N* = record *N*).
3. For each known CSV channel, Pearson-correlate its series against a `u16` (or
   `u8`) value read at **every** byte offset; the offset with |r| ≈ 1.0 is the
   channel, and the linear fit gives the scale.
4. Overlapping clusters (e.g. oil-pressure / oil-temp / fuel-pressure / coolant
   packed into bytes 111–115) were pinned by **dumping raw bytes next to the CSV
   truth** — temperatures turned out to be single-byte integers, pressures a
   dominant high byte.

Every decoded channel matches the EMU CSV export to the decimal. (The only
discrepancies are ~0.8% of rows where EMU's own CSV export jitters ±1–2 frames
against the binary — so this converter is actually *more* faithful than
re-exporting CSV from the EMU Client.)

This was reverse-engineered for **EMU Black V2** (firmware 2.169) and verified
on firmware 2.176. **EMU Black
V3** writes a different `.emublog3` layout, which is **not** supported.

---

## Contributing: add a channel

The channel map lives in [`src/emublog2mlv/core.py`](src/emublog2mlv/core.py) as
the `CHANNELS` table: `(name, unit, offset, kind, scale, extra)`. To map a new
channel, get a log that *exercises* it (e.g. a boost pull for boost/knock/EGT),
export it to CSV from EMU Client, correlate each byte offset against the CSV
column, verify the decode against the CSV, then add a row. PRs welcome.

Run the tests:

```bash
pip install -e ".[dev]"
pytest -q
```

---

## License

[MIT](LICENSE) © 2026 Eric W
