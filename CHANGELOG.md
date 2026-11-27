# Changelog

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
