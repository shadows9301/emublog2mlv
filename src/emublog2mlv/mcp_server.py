"""
MCP (Model Context Protocol) server exposing emublog2mlv as AI-callable tools.

Run it as a stdio MCP server:

    emublog2mlv-mcp
    # or: python -m emublog2mlv.mcp_server

Register it with an MCP client (Claude Desktop / Claude Code), e.g.:

    claude mcp add emublog2mlv -- emublog2mlv-mcp

Tools exposed:
    convert_emublog(input_path, output_format="msl", output_path=None) -> stats
    emublog_summary(input_path) -> metadata + per-channel min/max/mean
    list_channels() -> the decoded channel map
    read_tune(tune_path, tables=None) -> VE / ignition / lambda tables + limiter settings
    lambda_by_cell(log_path, tune_path=None, ...) -> measured vs target lambda per cell
    suggest_ve(log_path, tune_path, ...) -> suggested veTable values
    find_knock(log_path) -> grouped knock events with ignition retard
    find_limiter(log_path, tune_path=None) -> suspected rev-limiter spans
"""
from __future__ import annotations

import os
from typing import Optional

from . import analysis
from . import tune as tune_mod
from .core import CHANNELS, DERIVED, convert, summarize

try:
    from mcp.server.fastmcp import FastMCP
except ImportError as exc:  # pragma: no cover - depends on optional extra
    raise SystemExit(
        "The MCP SDK is not installed. Install it with:\n"
        "    pip install \"emublog2mlv[mcp]\"\n"
        "or:\n"
        "    pip install mcp"
    ) from exc

mcp = FastMCP("emublog2mlv")


def _require_file(path: str) -> None:
    if not os.path.isfile(path):
        raise FileNotFoundError(f"input_path not found or not a file: {path}")


@mcp.tool()
def convert_emublog(
    input_path: str,
    output_format: str = "msl",
    output_path: Optional[str] = None,
) -> dict:
    """Convert an ECU Master EMU Black ``.emublog`` binary log into a
    MegaLogViewer HD log.

    Args:
        input_path: path to the ``.emublog`` file.
        output_format: ``"msl"`` (tab-delimited MegaSquirt log, default) or ``"csv"``.
        output_path: where to write; if omitted, derived from ``input_path``.

    Returns conversion stats: input, output, format, records, duration_s,
    channels, sample_rate_hz, trailing_bytes.
    """
    _require_file(input_path)
    return convert(input_path, output_path, output_format)


@mcp.tool()
def emublog_summary(input_path: str) -> dict:
    """Decode an ``.emublog`` and return metadata plus per-channel
    min/max/mean/first/last — without writing any file. Use this to inspect a
    log (e.g. find a lean spot or check fuel pressure) before converting.
    """
    _require_file(input_path)
    return summarize(input_path)


@mcp.tool()
def list_channels() -> list:
    """List the channels this converter decodes (name, unit, byte offset, width,
    scale). Useful to understand or extend the channel map.
    """
    out = []
    for name, unit, off, kind, scale, extra in CHANNELS:
        out.append({
            "name": name, "unit": unit, "offset": off,
            "kind": kind, "scale": scale, "bit": extra,
        })
    for name, unit, _fn in DERIVED:
        out.append({"name": name, "unit": unit, "kind": "derived"})
    return out


@mcp.tool()
def read_tune(tune_path: str, tables: Optional[list] = None) -> dict:
    """Read an EMU Black ``.emub`` tune: firmware version, key limiter / fuel-cut
    / closed-loop settings, and the requested tables (default: veTable,
    ignTable, lambdaTable) with their RPM x MAP axes. ``values[r][c]`` is the
    cell at rows_axis[r] (rpm) x cols_axis[c] (kPa).
    """
    _require_file(tune_path)
    t = tune_mod.read_tune(tune_path)
    out = {"version": t["version"], "key_settings": tune_mod.key_settings(t), "tables": {}}
    for name in tables or ["veTable", "ignTable", "lambdaTable"]:
        try:
            out["tables"][name] = tune_mod.get_table(t, name)
        except (KeyError, ValueError) as e:
            out["tables"][name] = {"error": str(e)}
    return out


@mcp.tool()
def lambda_by_cell(
    log_path: str,
    tune_path: Optional[str] = None,
    min_samples: int = 10,
    trusted_only: bool = True,
    filters: Optional[dict] = None,
) -> dict:
    """Measured vs target lambda per RPM x MAP cell, after dropping samples that
    lie (engine off, cold, overrun fuel cut and its transients, saturated
    sensor, accel enrichment, rev limiter). With ``tune_path`` the cells are the
    tune's own veTable axes and the rev limit comes from the tune.

    Per cell: hits, lambda, target, err_pct (+ lean / - rich), std_err_pct,
    afr_delta (AFRTarget - AFR, + rich), logged_ve, trusted. ``filter_stats``
    says how many samples each filter removed. Override filters with e.g.
    ``{"min_clt": 70, "lag_s": 0.15}``. Accepts .emublog or a converted .csv/.msl.
    """
    _require_file(log_path)
    res = analysis.lambda_table(log_path, tune_path=tune_path,
                                min_samples=min_samples, filters=filters)
    if trusted_only:
        res["cells"] = [c for c in res["cells"] if c["trusted"]]
    return res


@mcp.tool()
def suggest_ve(
    log_path: str,
    tune_path: str,
    min_samples: int = 20,
    max_change_pct: float = 15.0,
    only_changes_above_pct: float = 1.0,
) -> dict:
    """Suggested veTable values: VE_new = VE_logged x lambda_measured /
    lambda_target, capped at +-max_change_pct, only for cells with enough
    samples. ``tune_mismatch`` marks cells where the tune file differs from the
    VE the ECU used in the log (tune edited after logging) — the suggestion is
    based on the logged VE. Returns only cells whose change exceeds
    ``only_changes_above_pct``.
    """
    _require_file(log_path)
    _require_file(tune_path)
    res = analysis.ve_corrections(log_path, tune_path, min_samples, max_change_pct)
    res["cells"] = [c for c in res["cells"]
                    if c["change_pct"] is not None
                    and abs(c["change_pct"]) >= only_changes_above_pct]
    return res


@mcp.tool()
def find_knock(log_path: str) -> dict:
    """Grouped knock events: time, RPM, MAP, TPS, lambda, max knock level vs
    engine noise, ignition before / minimum (retard_deg) and the cylinders
    (assuming KnockIgnEvent is a per-cylinder bitmask — tentative).
    ``retard_deg`` = max(IgnFromTable - IgnitionAngle); ``cel_knock`` = the
    ECU raised the knock check-engine bit.  ``likely_noise`` marks
    cranking / light-load events the ECU did not act on.
    """
    _require_file(log_path)
    return analysis.knock_events(log_path)


@mcp.tool()
def find_cel(log_path: str) -> dict:
    """Check-engine (CEL) spans from the ``CheckEngineCode`` channel with the
    bits decoded where known (0x80 = knock, inferred); unknown bits are raw.
    """
    _require_file(log_path)
    return analysis.cel_events(log_path)


@mcp.tool()
def check_trigger(log_path: str) -> dict:
    """Trigger / sync health without a trigger scope: sync losses
    (``TriggerSyncStatus`` < 2 while running, ``ECUState`` falling back),
    on which crank tooth the cam edge lands per RPM band (and how often it
    flips between neighbouring teeth), lost / extra teeth (``tooth_errors``:
    cam edge far from its usual tooth), ECU restarts while the engine runs,
    and RPM anomalies (spikes, drops to 0, saw-tooth). Use it to tell trigger faults from wheel hop / wheelspin.
    """
    _require_file(log_path)
    return analysis.trigger_check(log_path)


@mcp.tool()
def check_warmup(log_path: str, clt_step: int = 5) -> dict:
    """Idle per coolant-temperature band: RPM vs IdleTarget, lambda vs target
    (wideband warm-up removed), warm-up / afterstart enrichment, idle ignition
    correction (negative = idle control pulling timing = too much idle air) and
    a hint for the warm-up enrichment that would hit the target lambda.
    """
    _require_file(log_path)
    return analysis.warmup_idle(log_path, clt_step=clt_step)


@mcp.tool()
def find_starts(log_path: str) -> dict:
    """Every engine start: cranking time, time to full sync, afterstart length,
    when the wideband became ready, and whether the run ended in a stall, a
    key-off or a failed start.
    """
    _require_file(log_path)
    return analysis.starts(log_path)


@mcp.tool()
def find_limiter(log_path: str, tune_path: Optional[str] = None) -> dict:
    """Spans where a rev limiter is probably cutting (from the tune's limit if
    ``tune_path`` is given, else full-throttle RPM plateaus). Lambda there reads
    falsely lean and should not be used for fueling decisions.
    """
    _require_file(log_path)
    return analysis.limiter_events(log_path, tune_path)


def main():
    mcp.run()


if __name__ == "__main__":
    main()
