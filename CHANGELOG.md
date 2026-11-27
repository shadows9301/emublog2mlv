# Changelog

## 1.7.0 — 2026-11-27

- `trigger_check()`:
  - new `tooth_errors`: lost / extra crank teeth show up as the cam edge landing
    on the "wrong" tooth (`CamSyncTooth` far from its usual value, normal jitter
    +-1). Samples above `min_rpm` are grouped into events; the verdict reports
    them even when sync held.
  - new `ecu_restart_while_running`: ECUState drops from 3/4 back to 1 with the
    engine turning (> 600 RPM) — ECU reset or hard sync loss (power / trigger).
    Reports MAP, TPS, battery and whether the wideband restarted its warm-up.
  - `sync_loss` only counts above `min_rpm` (600), so the normal sync drop while
    the engine stops is no longer reported.
- `starts()`: a start is any exit from ECUState 1 (also straight into 3/4 after
  a log gap); `kind` = start / start_no_cranking_logged / restart_while_running;
  new end `ecu_reset_or_sync_loss`; `wideband_ready_s` = end of the warm-up run.
- `wideband_not_ready()`: also flags a frozen wideband — any value held >= 5 s
  while RPM moved > 400 or MAP > 15 kPa (seen for 52 s after a stall).
- `limiter_mask`: plateau detection needs RPM to stop climbing (`max_climb`,
  0.5 s window), so slow high-gear pulls are no longer taken for the limiter.

## 1.6.0 — 2026-11-27

- Wideband warm-up filter: for ~25-40 s after every start the ECU logs lambda
  frozen at 1.008 (raw 129/128). `wideband_not_ready()` flags runs of that value
  lasting >= 1 s; `lambda_table` / `ve_corrections` drop them
  (`filter_stats["wb_not_ready"]`, filter `exclude_wb_not_ready`).
- `analysis.warmup_idle()` — idle per CLT band: RPM vs IdleTarget, lambda vs
  target, warm-up / afterstart enrichment, idle ignition correction, and a
  warm-up enrichment hint.
- `analysis.starts()` — per start: cranking time, time to full sync, afterstart
  length, wideband-ready time, end = stall? / key_off? / failed_start.
- MCP: new tools `check_warmup`, `find_starts`.

## 1.5.0 — 2026-11-27

- 7 new channels, each matched to a fw 2.176 EMU CSV export on all 34554 rows:
  `CamSyncTooth` (u8 @ 91), `TriggerSyncStatus` (bits 0-1 of byte 219:
  0 none / 1 partial / 2 full), `ECUState` (bits 2-4 of byte 219; 1 key-on,
  2 cranking, 3 afterstart, 4 running — meaning inferred), `AfterstartEnrich`
  (u8 @ 33, %), `WarmupEnrich` (u8 @ 14, %), `FWarmupCorrActive` (bit 0 of
  byte 215), `CheckEngineCode` (u8 @ 141, bitmask). New decoder kind `bits`.
- `analysis.trigger_check()` — sync losses, cam-edge tooth per RPM band and its
  flips, RPM anomalies (spike / drop to 0 / saw-tooth).
- `analysis.cel_events()` — check-engine spans; bit 0x80 = knock (inferred: it
  followed both knock retards in the sample log).
- `knock_events()`: `retard_deg` is now max(IgnFromTable - IgnitionAngle)
  (the old "angle before - min angle" also counted the table moving during a
  tip-in); new `ecu_retarded` / `cel_knock`; an event the ECU acted on is never
  `likely_noise`.
- MCP: new tools `check_trigger`, `find_cel`.

## 1.4.0 — 2026-11-27

- New `emublog2mlv.tune`: read EMU Black `.emub` tune files (XML) — firmware
  version, limiter / fuel-cut / closed-loop settings, and `veTable`, `ignTable`,
  `lambdaTable` with their axes. `ignTable` (sbyte / 2) is verified against the
  logged `IgnFromTable` (median error 0.25 deg on a fw 2.176 log); the
  `lambdaTable` axis pairing is tentative.
- New `emublog2mlv.analysis`:
  - `lambda_table()` — measured vs target lambda per RPM x MAP cell with filters
    for engine off, cold engine, overrun fuel cut (and +-0.5 s around it), a
    saturated wideband, accel enrichment, rev limiter, plus a wideband lag.
  - `ve_corrections()` — suggested `veTable` values (VE_logged x λ/λtarget,
    capped), flagging cells where the tune file differs from the VE in the log.
  - `knock_events()` — grouped knock events with ignition retard and cylinders.
  - `limiter_events()` — rev-limiter spans. Limits come from each tune: main
    soft/hard limit plus enabled CLT / oil-temp protection limits, applied per
    sample only when that temperature condition is met. Full-throttle RPM
    plateaus (launch control, flat shift, unknown limits) are reported as
    `unconfirmed`, or as the events themselves when no tune is given.
- MCP server: new tools `read_tune`, `lambda_by_cell`, `suggest_ve`,
  `find_knock`, `find_limiter`.
- Pin the optional MCP dependency to `mcp>=1.2.0,<2`: mcp 2.x renamed
  `FastMCP`, so `emublog2mlv-mcp` failed to start on a fresh install.

## 1.3.0 — 2026-11-27

- Add knock channels `KnockLevel` (u16 @ 56), `KnockEngineNoise` (u16 @ 50),
  both V = raw × 5/65280, and `KnockIgnEvent` (u8 @ 175, raw — looks like a
  per-cylinder bitmask, tentative). Mapped from a fw 2.176 drive with real knock
  events: r = 1.0 and max error 0.0007 V vs the EMU Client CSV export. The same
  bytes decode sanely on the 2.169 sample (noise ≈ 1.88 V, level 0 in cruise).

## 1.2.1 — 2026-11-27

- Fix `Lambda` (and the derived `AFR`) on EMU Black firmware **2.176**: lambda is
  a single byte (`u8` @ 43, /128), not a `u16`. Byte 44 belongs to another
  channel; it is always 0 on 2.169 but non-zero on 2.176, which turned e.g.
  1.008 into 21.008. Verified against a 34 554-row EMU Client CSV export from
  2.176 (max error 0.0005, i.e. rounding). 2.169 output is unchanged.

## 1.2.0 — 2026-06-15

- Expand the decoded channel map to **31 measured + 2 derived** (was 24 + 2). New
  channels, all r ≈ 1.0 and decode-verified against EMU CSV exports:
  `AccelEnrichment`, `AccelEnrichmentPW`, `KnockSensor`, `BatteryVoltage` (from
  cruise logs), and `BoostTarget`, `BoostDC`, `BoostDCFromTable` (from a boost drive).

## 1.1.0 — 2026-06-15

- Add a simple desktop **GUI** (`emublog2mlv-gui`, Tkinter / standard library):
  pick files or a whole folder, choose `.msl`/`.csv`, set the output folder or a
  custom name (single file), and batch-convert with a progress bar.
- Ship a second standalone `emublog2mlv-gui.exe` (windowed) alongside the CLI exe.
- New `core.planned_output()` helper resolving output paths for batch/GUI use.

## 1.0.0 — 2026-06-14

First release.

- Decode ECU Master EMU Black **V2** `.emublog` binary logs (12-byte header +
  308-byte records, gzip-compressed) to MegaLogViewer HD `.msl` (tab-delimited)
  or `.csv`.
- 24 verified channels + 2 derived (AFR, AFR target), validated to the decimal
  against row-aligned EMU CSV exports.
- frameStamp-anchored, drift-free time base (handles the real ~25.18 Hz rate).
- Three interfaces: CLI (`emublog2mlv`), Python library, and an MCP server
  (`emublog2mlv-mcp`) exposing `convert_emublog`, `emublog_summary`,
  `list_channels`.
- Standalone Windows `.exe` (no Python required), built via PyInstaller and
  attached to GitHub Releases by CI.
