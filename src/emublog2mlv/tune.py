"""
Read an ECU Master EMU Black project / tune file (``.emub``).

An ``.emub`` is plain XML::

    <project version="2.176">
      <variables> <symbol name="rpmLimit" value="7700" storage="word" .../> ... </variables>
      <tables>    <symbol name="veTable" storage="u12" width="16" height="20"
                          data="1C5 1D3 ..."/> ... </tables>
    </project>

``data`` holds hexadecimal raw values, row-major, ``height`` rows of ``width``
values.  Signed storages (``sbyte``, ``sword``) are two's complement.

Known tables (axes/scales verified against an EMU Black fw 2.176 log, where the
logged ``IgnFromTable`` matches ``ignTable`` interpolation to ~0.25 deg):

* ``veTable``     u12 /10 -> VE %,   rows ``rpmBins`` (20), cols ``mapBins`` (16)
* ``ignTable``    sbyte /2 -> deg,   rows ``rpmBins`` (20), cols ``mapBins`` (16)
* ``lambdaTable`` ubyte /100 -> lambda, rows ``rpmBins10`` (10), cols
  ``mapBinsL8`` (8)  — axis pairing is the best fit found but *tentative*.

Only MAP-based fueling (``fuelingType`` = 0, speed density) is described here.
"""
from __future__ import annotations

import xml.etree.ElementTree as ET

_BITS = {"ubyte": 8, "sbyte": 8, "word": 16, "sword": 16, "u12": 12,
         "dword": 32, "sdword": 32}
_SIGNED = {"sbyte", "sword", "sdword"}

# name -> (unit, scale, row-axis table, col-axis table, note)
KNOWN_TABLES = {
    "veTable":     ("%",      0.1,  "rpmBins",   "mapBins",   ""),
    "veTable2":    ("%",      0.1,  "rpmBins",   "mapBins",   "second VE table (table switching)"),
    "ignTable":    ("deg",    0.5,  "rpmBins",   "mapBins",   ""),
    "ignTable2":   ("deg",    0.5,  "rpmBins",   "mapBins",   "second ignition table"),
    "lambdaTable": ("lambda", 0.01, "rpmBins10", "mapBinsL8", "axes tentative"),
    "lambdaTable2": ("lambda", 0.01, "rpmBins10", "mapBinsL8", "axes tentative"),
}

# Variables that matter when reading a log (limiters, fuel cut, closed loop).
KEY_VARIABLES = [
    "rpmLimit", "revLimit", "enableSoftRevLimiter", "softRevLimiterCutType",
    "softLimiterCurSparkPercent", "lowCLTSValue", "highCLTSValue",
    "lowCLTSRevLimiter", "lowCLTSSoftRevLimiter",
    "highCLTSRevLimiter", "highCLTSSoftRevLimiter",
    "enableHighCLTProtection", "enableLowCLTProtection",
    "enableHighOilTempProtection", "enableLowOilTempProtection",
    "highOilTempValue", "lowOilTempValue",
    "highOilTempRevLimiter", "highOilTempSoftRevLimiter",
    "lowOilTempRevLimiter", "lowOilTempSoftRevLimiter",
    "lcHardCutRPM1", "lcHardCutRPM2",
    "fuelCutAbovePressure", "fuelCutUnderPressure", "fuelCutTPSLimit",
    "fuelCutAboveRPM", "flatShiftCutOffRPM", "boostEnabled", "lgEnable",
    "shortTermMaxMAP", "fuelingType", "tblSwitchVE", "tblSwitchIGN",
    "tblSwitchAFR",
]


def _decode(raw_hex, storage):
    bits = _BITS.get(storage, 16)
    out = []
    for tok in raw_hex.split():
        v = int(tok, 16)
        if storage in _SIGNED and v >= 1 << (bits - 1):
            v -= 1 << bits
        out.append(v)
    return out


def read_tune(path):
    """Parse an ``.emub`` into ``{"version", "variables", "tables"}``.

    ``variables``: ``{name: int|str}``.  ``tables``: ``{name: {"storage",
    "width", "height", "raw"}}`` where ``raw`` is a list of rows (or a flat list
    for 1-row axis tables) of unscaled integers.
    """
    root = ET.parse(path).getroot()
    if root.tag != "project":
        raise ValueError(f"{path}: not an EMU project file (root <{root.tag}>)")
    variables = {}
    vnode = root.find("variables")
    for s in (vnode if vnode is not None else []):
        val = s.get("value")
        try:
            variables[s.get("name")] = int(val)
        except (TypeError, ValueError):
            variables[s.get("name")] = val
    tables = {}
    tnode = root.find("tables")
    for s in (tnode if tnode is not None else []):
        data = s.get("data")
        if data is None:
            continue
        w, h = int(s.get("width", "1")), int(s.get("height", "1"))
        vals = _decode(data, s.get("storage", "word"))
        raw = vals if h == 1 else [vals[r * w:(r + 1) * w] for r in range(h)]
        tables[s.get("name")] = {"storage": s.get("storage"), "width": w,
                                 "height": h, "raw": raw}
    return {"version": root.get("version"), "variables": variables, "tables": tables}


def get_table(tune, name):
    """Return a scaled, labelled known table::

        {"name", "unit", "rows_axis": {"name", "values"}, "cols_axis": {...},
         "values": [[...], ...], "note"}

    ``values[r][c]`` is the cell at ``rows_axis[r]`` x ``cols_axis[c]``.
    """
    if name not in KNOWN_TABLES:
        raise KeyError(f"unknown table {name!r}; known: {sorted(KNOWN_TABLES)}")
    unit, scale, rows_name, cols_name, note = KNOWN_TABLES[name]
    t = tune["tables"].get(name)
    if t is None:
        raise KeyError(f"table {name!r} not present in this tune")
    rows = tune["tables"][rows_name]["raw"]
    cols = tune["tables"][cols_name]["raw"]
    if len(t["raw"]) != len(rows) or len(t["raw"][0]) != len(cols):
        raise ValueError(f"{name}: {t['height']}x{t['width']} does not match axes "
                         f"{rows_name}({len(rows)}) x {cols_name}({len(cols)})")
    values = [[round(v * scale, 3) for v in row] for row in t["raw"]]
    return {"name": name, "unit": unit,
            "rows_axis": {"name": rows_name, "unit": "rpm", "values": list(rows)},
            "cols_axis": {"name": cols_name, "unit": "kPa", "values": list(cols)},
            "values": values, "note": note}


def key_settings(tune):
    """The limiter / fuel-cut / closed-loop variables worth knowing for log review."""
    v = tune["variables"]
    return {k: v[k] for k in KEY_VARIABLES if k in v}


def interpolate(table, rpm, load):
    """Bilinear lookup in a table returned by :func:`get_table` (clamped at edges)."""
    ys, xs, vals = table["rows_axis"]["values"], table["cols_axis"]["values"], table["values"]

    def locate(axis, x):
        if x <= axis[0]:
            return 0, 0.0
        if x >= axis[-1]:
            return len(axis) - 2, 1.0
        for i in range(len(axis) - 1):
            if axis[i] <= x <= axis[i + 1]:
                return i, (x - axis[i]) / (axis[i + 1] - axis[i])
        return len(axis) - 2, 1.0

    j, fy = locate(ys, rpm)
    i, fx = locate(xs, load)
    return (vals[j][i] * (1 - fx) * (1 - fy) + vals[j][i + 1] * fx * (1 - fy)
            + vals[j + 1][i] * (1 - fx) * fy + vals[j + 1][i + 1] * fx * fy)
