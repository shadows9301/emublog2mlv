"""
Tuning analysis on decoded EMU Black logs (standard library only).

Everything here works on a decoded ``.emublog`` (or a ``.csv`` / ``.msl``
written by this package) and returns plain dicts / lists so the results can be
printed as JSON or handed to an AI through the MCP server.

* :func:`lambda_table`   – measured vs target lambda per RPM x MAP cell, with
  filters that drop samples which would lie (engine off, overrun fuel cut,
  saturated sensor, cold engine, accel enrichment, rev limiter).
* :func:`ve_corrections` – suggested VE per cell of the tune's ``veTable``.
* :func:`knock_events`   – grouped knock events with ignition retard.
* :func:`limiter_events` – full-throttle RPM plateaus that look like a rev
  limiter (the wideband reads falsely lean there under spark cut).
"""
from __future__ import annotations

import bisect
import csv
import math
import os

from . import core

# EMU Black's default VE / ignition axes, used when no tune is supplied.
DEFAULT_RPM_BINS = [750, 1158, 1566, 1974, 2382, 2789, 3197, 3605, 4013, 4421,
                    4829, 5237, 5645, 6053, 6461, 6868, 7276, 7684, 8092, 8500]
DEFAULT_MAP_BINS = [20, 30, 40, 50, 70, 90, 110, 130, 150, 170, 190, 210, 230,
                    253, 272, 310]

DEFAULT_FILTERS = {
    "min_rpm": 600,         # engine running
    "min_clt": 60,          # warm engine (warm-up enrichment distorts lambda)
    "min_lambda": 0.5,      # sensor not warmed / invalid below this
    "max_lambda": 1.85,     # LSU saturates ~1.89 on overrun cut
    "min_pw": 0.05,         # InjectorsPW <= this => fuel cut
    "exclude_accel": True,  # drop samples with AccelEnrichment > 0
    "exclude_limiter": True,  # drop suspected rev-limiter plateaus
    "lag_s": 0.1,           # wideband transport delay: lambda(t + lag) vs target(t)
    "near_cut_s": 0.5,      # drop samples this close to an overrun fuel cut (transients)
    "max_rpm": None,
    "min_tps": None,
    "exclude_wb_not_ready": True,  # wideband warming up: ECU logs a frozen 1.008
}

# While the wideband heater warms up (~25-40 s after every start on the sample
# car) the ECU logs lambda frozen at raw 129/128 = 1.0078.
WB_NOT_READY = 129 / 128


def wideband_not_ready(rows, min_s=1.0, tol=0.0015, frozen_s=5.0,
                       frozen_rpm_span=400, frozen_map_span=15):
    """True where the logged lambda is not a live reading:

    * frozen at the "not ready" value 1.008 for >= ``min_s`` (heater warm-up,
      ~25-40 s after every start), or
    * frozen at *any* identical value for >= ``frozen_s`` while RPM moved by
      more than ``frozen_rpm_span`` or MAP by more than ``frozen_map_span`` -
      a live wideband cannot stay bit-identical through that (seen after a
      stall + quick restart: lambda held its last value for ~50 s).
      The lean-saturated value on overrun cut (>= 1.85) is left to the
      fuel-cut filters.
    """
    n = len(rows)
    out = [False] * n
    i = 0
    while i < n:
        k = i
        lam = rows[i].get("Lambda", 0)
        while k + 1 < n and rows[k + 1].get("Lambda", 0) == lam:
            k += 1
        dur = rows[k]["Time"] - rows[i]["Time"]
        bad = False
        if abs(lam - WB_NOT_READY) < tol and dur >= min_s:
            bad = True
        elif dur >= frozen_s and lam < 1.85:
            # ignore the last 0.5 s: the sensor lags a sudden blip
            seg = [r for r in rows[i:k + 1] if r["Time"] <= rows[k]["Time"] - 0.5]
            rpm = [r["RPM"] for r in seg]
            mp = [r["MAP"] for r in seg]
            bad = (max(rpm) - min(rpm) > frozen_rpm_span) or (max(mp) - min(mp) > frozen_map_span)
        if bad:
            for m in range(i, k + 1):
                out[m] = True
        i = k + 1
    return out


# --------------------------------------------------------------------------- io
def load_rows(path):
    """Return a list of row dicts (``Time`` + channels) from ``.emublog`` or a
    ``.csv`` / ``.msl`` written by this package."""
    ext = os.path.splitext(path)[1].lower()
    if ext in (".csv", ".msl"):
        sep = "," if ext == ".csv" else "\t"
        with open(path, newline="") as f:
            lines = f.read().splitlines()
        if lines and lines[0].startswith('"MLVHD'):
            lines = lines[1:]
        names = lines[0].split(sep)
        rows = []
        for line in lines[2:]:                      # skip units row
            if not line.strip():
                continue
            vals = line.split(sep)
            rows.append({n: float(v) if v not in ("", None) else 0.0
                         for n, v in zip(names, vals)})
        return rows
    rows = []
    for t, rec in core.iter_rows(path):
        rec = dict(rec)
        rec["Time"] = t
        rows.append(rec)
    return rows


def _rows(log):
    return load_rows(log) if isinstance(log, str) else log


# ---------------------------------------------------------------- helpers
def _locate(axis, x):
    """(index i, fraction f) so that x ~ axis[i]*(1-f) + axis[i+1]*f, clamped."""
    if x <= axis[0]:
        return 0, 0.0
    if x >= axis[-1]:
        return len(axis) - 2, 1.0
    i = bisect.bisect_right(axis, x) - 1
    return i, (x - axis[i]) / (axis[i + 1] - axis[i])


def _nearest(axis, x):
    i, f = _locate(axis, x)
    return i + 1 if f >= 0.5 else i


def _lagged_index(times, i, lag_s):
    if lag_s <= 0:
        return i
    j = bisect.bisect_left(times, times[i] + lag_s, lo=i)
    return min(j, len(times) - 1)


def soft_limit_from_tune(tune_path):
    """Main rev limit configured in an ``.emub`` (or None).

    Soft limit (``revLimit``) when the soft limiter is enabled, else the hard
    limit (``rpmLimit``).  The CLT / oil-temperature protection limits
    (``*CLTSRevLimiter``, ``*OilTempRevLimiter``) are deliberately ignored:
    they only apply when that protection is enabled AND the temperature is
    outside its window, which a plain RPM threshold cannot express.
    """
    from . import tune as _tune
    v = _tune.read_tune(tune_path)["variables"]
    cands = []
    if v.get("enableSoftRevLimiter"):
        cands.append(v.get("revLimit"))
    cands.append(v.get("rpmLimit"))
    cands = [c for c in cands if isinstance(c, int) and c > 1000]
    return min(cands) if cands else None


def rev_limits_from_tune(tune_path):
    """All rev limits configured in an ``.emub``, with the conditions they apply under.

    Returns ``{"main": rpm|None, "protections": [...]}`` where each protection is
    ``{"name", "channel", "op", "threshold", "soft", "hard"}`` and is listed only
    if enabled in the tune.  ``op`` is ``">"`` (high-temp protection) or ``"<"``
    (low-temp protection); the protection limit applies only to samples whose
    ``channel`` satisfies ``channel op threshold``.
    """
    from . import tune as _tune
    v = _tune.read_tune(tune_path)["variables"]
    prots = []
    spec = [("highCLT", "CLT", ">", "enableHighCLTProtection", "highCLTSValue",
             "highCLTSSoftRevLimiter", "highCLTSRevLimiter"),
            ("lowCLT", "CLT", "<", "enableLowCLTProtection", "lowCLTSValue",
             "lowCLTSSoftRevLimiter", "lowCLTSRevLimiter"),
            ("highOilTemp", "OilTemp", ">", "enableHighOilTempProtection",
             "highOilTempValue", "highOilTempSoftRevLimiter", "highOilTempRevLimiter"),
            ("lowOilTemp", "OilTemp", "<", "enableLowOilTempProtection",
             "lowOilTempValue", "lowOilTempSoftRevLimiter", "lowOilTempRevLimiter")]
    for name, ch, op, en, thr, soft, hard in spec:
        if v.get(en) and isinstance(v.get(thr), (int, float)):
            prots.append({"name": name, "channel": ch, "op": op, "threshold": v[thr],
                          "soft": v.get(soft), "hard": v.get(hard)})
    return {"main": soft_limit_from_tune(tune_path), "protections": prots}


def _sample_limit(r, limits):
    """Effective rev limit for one sample (or None)."""
    if limits is None:
        return None
    if isinstance(limits, (int, float)):
        return limits
    cands = [limits.get("main")]
    for p in limits.get("protections", ()):
        x = r.get(p["channel"])
        if x is None:
            continue
        if (p["op"] == ">" and x > p["threshold"]) or (p["op"] == "<" and x < p["threshold"]):
            cands += [p["soft"], p["hard"]]
    cands = [c for c in cands if isinstance(c, (int, float)) and c > 1000]
    return min(cands) if cands else None


def limiter_mask(rows, min_tps=60, min_rpm=4500, window_s=0.5, max_spread=400,
                 limit_rpm=None, margin=200, plateau=True, max_climb=60):
    """True where a rev limiter is (probably) cutting.

    Two detectors, OR-ed together:

    * tune limit — ``limit_rpm`` is a number or the dict from
      :func:`rev_limits_from_tune`; the effective limit is computed per sample
      (temperature protections apply only when their condition is met).  Hit if
      TPS >= ``min_tps`` and RPM >= limit - ``margin``.
    * RPM plateau (``plateau=True``) — RPM stays within ``max_spread`` for
      +-``window_s`` at TPS >= ``min_tps`` and RPM >= ``min_rpm``.  Catches
      limits the tune can't tell us about (launch control, flat shift, a log
      without its tune, a different car).

    Samples are padded by ``window_s`` on both sides, because the wideband
    keeps reading lean for a moment afterwards.
    """
    n = len(rows)
    times = [r["Time"] for r in rows]
    hit = [False] * n
    for i, r in enumerate(rows):
        if r.get("TPS", 0) < min_tps:
            continue
        lim = _sample_limit(r, limit_rpm)
        if lim is not None and r["RPM"] >= lim - margin:
            hit[i] = True
            continue
        if not plateau or r["RPM"] < min_rpm:
            continue
        a = bisect.bisect_left(times, times[i] - window_s)
        b = bisect.bisect_right(times, times[i] + window_s)
        seg = rows[a:b]
        if len(seg) < 3 or seg[0]["Time"] > times[i] - 0.8 * window_s \
                or seg[-1]["Time"] < times[i] + 0.8 * window_s:
            continue  # need the full window (no edge / gap artefacts)
        rpms = [s["RPM"] for s in seg]
        # a limiter holds RPM: no net climb across the window.  A pull in a
        # high gear also has a small spread but keeps climbing.
        if max(rpms) - min(rpms) <= max_spread and min(rpms) >= min_rpm \
                and abs(_climb(rpms)) <= max_climb:
            hit[i] = True
    return _pad(times, hit, window_s)


def _climb(vals):
    """Mean of the last third minus mean of the first third (robust to bounce)."""
    k = max(1, len(vals) // 3)
    return sum(vals[-k:]) / k - sum(vals[:k]) / k


def _pad(times, flags, pad_s):
    """Extend True flags by ``pad_s`` seconds on both sides."""
    out = list(flags)
    n = len(flags)
    for i, f in enumerate(flags):
        if not f:
            continue
        a = bisect.bisect_left(times, times[i] - pad_s)
        b = bisect.bisect_right(times, times[i] + pad_s)
        for k in range(a, min(b, n)):
            out[k] = True
    return out


def _valid(rows, f, limit_rpm=None):
    """Yield (i, j) pairs: sample i passes the filters and j is its lagged lambda index."""
    times = [r["Time"] for r in rows]
    lim = limiter_mask(rows, limit_rpm=limit_rpm) if f["exclude_limiter"] else None
    cut = [r.get("InjectorsPW", 1) <= f["min_pw"] and r["RPM"] >= f["min_rpm"] for r in rows]
    near_cut = _pad(times, cut, f["near_cut_s"]) if f["near_cut_s"] else cut
    wb_nr = wideband_not_ready(rows) if f.get("exclude_wb_not_ready", True) else None
    stats = {"total": len(rows), "engine_off": 0, "wb_not_ready": 0, "cold": 0, "fuel_cut": 0,
             "near_fuel_cut": 0, "lambda_invalid": 0, "accel": 0, "limiter": 0,
             "rpm_tps_range": 0, "used": 0}
    out = []
    for i, r in enumerate(rows):
        if r["RPM"] < f["min_rpm"]:
            stats["engine_off"] += 1
            continue
        if f["min_clt"] is not None and r.get("CLT", 999) < f["min_clt"]:
            stats["cold"] += 1
            continue
        if cut[i]:
            stats["fuel_cut"] += 1
            continue
        if near_cut[i]:
            stats["near_fuel_cut"] += 1
            continue
        if (f["max_rpm"] is not None and r["RPM"] > f["max_rpm"]) or \
           (f["min_tps"] is not None and r.get("TPS", 0) < f["min_tps"]):
            stats["rpm_tps_range"] += 1
            continue
        if f["exclude_accel"] and r.get("AccelEnrichment", 0) > 0:
            stats["accel"] += 1
            continue
        if lim is not None and lim[i]:
            stats["limiter"] += 1
            continue
        j = _lagged_index(times, i, f["lag_s"])
        if wb_nr is not None and (wb_nr[i] or wb_nr[j]):
            stats["wb_not_ready"] += 1
            continue
        lam = rows[j]["Lambda"]
        if not (f["min_lambda"] <= lam <= f["max_lambda"]) or r.get("LambdaTarget", 0) <= 0:
            stats["lambda_invalid"] += 1
            continue
        out.append((i, j))
    stats["used"] = len(out)
    return out, stats


def _filters(overrides):
    f = dict(DEFAULT_FILTERS)
    for k, v in (overrides or {}).items():
        if k not in f:
            raise KeyError(f"unknown filter {k!r}; known: {sorted(f)}")
        f[k] = v
    return f


def _axes_from_tune(tune_path):
    from . import tune as _tune
    t = _tune.read_tune(tune_path)
    ve = _tune.get_table(t, "veTable")
    return t, ve, ve["rows_axis"]["values"], ve["cols_axis"]["values"]


# ------------------------------------------------------------- lambda table
def lambda_table(log, tune_path=None, rpm_bins=None, map_bins=None,
                 min_samples=10, filters=None):
    """Measured vs target lambda per RPM x MAP cell.

    Each sample is spread over its 4 neighbouring cells with bilinear weights
    (like MegaLogViewer's weighted histogram); ``hits`` counts samples whose
    *nearest* cell is this one (like EMU Autotune's NUM SAMPLES).

    Per cell: ``hits``, ``weight``, ``lambda``, ``target``, ``err_pct``
    (measured/target - 1, %: + = lean, - = rich), ``afr_delta`` (AFRTarget -
    AFR as in MLV: + = rich), ``std_err_pct`` and ``trusted`` (hits >=
    ``min_samples``).
    """
    rows = _rows(log)
    ve_tbl = None
    limit_rpm = None
    if tune_path:
        from . import tune as _tune
        _t, ve_tbl, rpm_bins, map_bins = _axes_from_tune(tune_path)
        limit_rpm = rev_limits_from_tune(tune_path)
    rpm_bins = list(rpm_bins or DEFAULT_RPM_BINS)
    map_bins = list(map_bins or DEFAULT_MAP_BINS)
    f = _filters(filters)
    pairs, stats = _valid(rows, f, limit_rpm)

    R, M = len(rpm_bins), len(map_bins)
    acc = [[{"w": 0.0, "hits": 0, "lam": 0.0, "tgt": 0.0, "e": 0.0, "e2": 0.0,
             "afr": 0.0, "ve": 0.0, "vt": 0.0} for _ in range(M)] for _ in range(R)]
    for i, j in pairs:
        r = rows[i]
        lam, tgt = rows[j]["Lambda"], r["LambdaTarget"]
        e = (lam / tgt - 1.0) * 100.0
        afr = (tgt - lam) * 14.7
        vt = _tune.interpolate(ve_tbl, r["RPM"], r["MAP"]) if ve_tbl else 0.0
        ri, rf = _locate(rpm_bins, r["RPM"])
        mi, mf = _locate(map_bins, r["MAP"])
        for dr, wr in ((0, 1 - rf), (1, rf)):
            for dm, wm in ((0, 1 - mf), (1, mf)):
                w = wr * wm
                if w <= 0:
                    continue
                c = acc[ri + dr][mi + dm]
                c["w"] += w
                c["lam"] += w * lam
                c["tgt"] += w * tgt
                c["e"] += w * e
                c["e2"] += w * e * e
                c["afr"] += w * afr
                c["ve"] += w * r.get("VE", 0.0)
                c["vt"] += w * vt
        acc[_nearest(rpm_bins, r["RPM"])][_nearest(map_bins, r["MAP"])]["hits"] += 1

    cells = []
    for a in range(R):
        for b in range(M):
            c = acc[a][b]
            if c["w"] <= 0:
                continue
            w = c["w"]
            mean_e = c["e"] / w
            var = max(c["e2"] / w - mean_e * mean_e, 0.0)
            cells.append({
                "rpm": rpm_bins[a], "map": map_bins[b], "row": a, "col": b,
                "hits": c["hits"], "weight": round(w, 2),
                "lambda": round(c["lam"] / w, 4), "target": round(c["tgt"] / w, 4),
                "err_pct": round(mean_e, 2), "std_err_pct": round(math.sqrt(var), 2),
                "afr_delta": round(c["afr"] / w, 3),
                "logged_ve": round(c["ve"] / w, 2),
                "trusted": c["hits"] >= min_samples,
            })
            if ve_tbl:
                cells[-1]["logged_vs_tune_pct"] = round((c["ve"] / c["vt"] - 1) * 100, 2) if c["vt"] else None
    return {"rpm_bins": rpm_bins, "map_bins": map_bins, "filters": f,
            "limit_rpm": limit_rpm, "filter_stats": stats, "min_samples": min_samples, "cells": cells}


def ve_corrections(log, tune_path, min_samples=20, max_change_pct=15.0,
                   filters=None):
    """Suggested ``veTable`` values from measured vs target lambda.

    For speed-density fueling, fuel ~ VE, so ``VE_new = VE_logged x
    (lambda_measured / lambda_target)``.  ``VE_logged`` is the VE the ECU was
    actually using in the log.  It is compared sample-by-sample with the tune
    file's interpolated VE; a difference above 2% means the tune was probably
    changed after the log was recorded and the cell is flagged ``tune_mismatch`` (the suggestion is still based on what was
    logged).  Changes are capped at +-``max_change_pct`` and only cells with
    ``hits >= min_samples`` get a suggestion.
    """
    from . import tune as _tune
    t, ve, rpm_bins, map_bins = _axes_from_tune(tune_path)
    lt = lambda_table(log, tune_path=tune_path, min_samples=min_samples,
                      filters=filters)
    out = []
    mismatches = 0
    for c in lt["cells"]:
        cur = ve["values"][c["row"]][c["col"]]
        item = {k: c[k] for k in ("rpm", "map", "hits", "err_pct", "std_err_pct",
                                  "logged_ve")}
        item["table_ve"] = cur
        d = c.get("logged_vs_tune_pct")
        item["logged_vs_tune_pct"] = d
        item["tune_mismatch"] = bool(d is not None and abs(d) > 2.0)
        mismatches += item["tune_mismatch"]
        if c["hits"] >= min_samples and c["logged_ve"] > 0:
            factor = 1.0 + c["err_pct"] / 100.0
            factor = min(max(factor, 1 - max_change_pct / 100), 1 + max_change_pct / 100)
            item["suggested_ve"] = round(c["logged_ve"] * factor, 1)
            item["change_pct"] = round((factor - 1) * 100, 2)
        else:
            item["suggested_ve"] = None
            item["change_pct"] = None
        out.append(item)
    return {"tune_version": t["version"], "rpm_bins": rpm_bins, "map_bins": map_bins,
            "min_samples": min_samples, "max_change_pct": max_change_pct,
            "filter_stats": lt["filter_stats"],
            "cells_with_suggestion": sum(1 for o in out if o["suggested_ve"] is not None),
            "cells_tune_mismatch": mismatches, "cells": out}


# ----------------------------------------------------------------- knock
def _cylinders(mask, n_cyl=8):
    return [b + 1 for b in range(n_cyl) if mask >> b & 1]


def knock_events(log, gap_s=0.3, low_load_map=60):
    """Group samples with ``KnockLevel > 0`` or ``KnockIgnEvent > 0`` into
    events.  Per event: start/end time, RPM, MAP, TPS, lambda at peak, max
    knock level, engine noise, ignition before the event, minimum ignition
    during it (``retard_deg``), and ``cylinders`` decoded from the OR of
    ``KnockIgnEvent`` *assuming it is a per-cylinder bitmask* (tentative).

    ``likely_noise`` is set for cranking / idle / light load (MAP < ``low_load_map``)
    where real detonation is unlikely and mechanical noise is the usual cause.
    """
    rows = _rows(log)
    if rows and "KnockLevel" not in rows[0]:
        raise ValueError("log has no KnockLevel channel (needs emublog2mlv >= 1.3.0)")
    idx = [i for i, r in enumerate(rows)
           if r.get("KnockLevel", 0) > 0 or r.get("KnockIgnEvent", 0) > 0]
    groups = []
    for i in idx:
        if groups and rows[i]["Time"] - rows[groups[-1][-1]]["Time"] <= gap_s:
            groups[-1].append(i)
        else:
            groups.append([i])
    events = []
    for g in groups:
        seg = [rows[i] for i in g]
        peak = max(seg, key=lambda r: r.get("KnockLevel", 0))
        before = rows[g[0] - 1] if g[0] > 0 else rows[g[0]]
        # ignition minimum over the event and a short tail (retard shows up late)
        tail_end = g[-1]
        while tail_end + 1 < len(rows) and rows[tail_end + 1]["Time"] - rows[g[-1]]["Time"] <= 0.3:
            tail_end += 1
        win = range(g[0], tail_end + 1)
        ign_min = min(rows[k]["IgnitionAngle"] for k in win)
        # knock retard = table angle - actual angle (the table itself moves with
        # RPM / MAP during a tip-in, so "angle before - angle min" over-states it)
        if "IgnFromTable" in rows[g[0]]:
            retard = max(rows[k]["IgnFromTable"] - rows[k]["IgnitionAngle"] for k in win)
        else:
            retard = before["IgnitionAngle"] - ign_min
        cel_end = min(len(rows), tail_end + 1 + 50)  # CEL shows up ~0.1-0.3 s later
        cel = any(int(rows[k].get("CheckEngineCode", 0)) & CEL_KNOCK_BIT
                  for k in range(g[0], cel_end))
        mask = 0
        for r in seg:
            mask |= int(r.get("KnockIgnEvent", 0))
        low = peak["RPM"] < 600 or peak["MAP"] < low_load_map
        events.append({
            "t_start": round(seg[0]["Time"], 3), "t_end": round(seg[-1]["Time"], 3),
            "samples": len(seg),
            "rpm": round(peak["RPM"]), "map": round(peak["MAP"]),
            "tps": round(peak.get("TPS", 0)), "lambda": peak.get("Lambda"),
            "knock_level_max": round(peak.get("KnockLevel", 0), 3),
            "engine_noise": round(peak.get("KnockEngineNoise", 0), 3),
            "ign_before": before["IgnitionAngle"], "ign_min": ign_min,
            "retard_deg": round(max(retard, 0), 1),
            "ecu_retarded": retard >= 1.0,
            "cel_knock": bool(cel),
            "ign_event_mask": mask, "cylinders": _cylinders(mask),
            # the ECU acted on it (retard or CEL) -> not noise, whatever the load
            "likely_noise": low and not cel and retard < 1.0,
        })
    return {"events": events,
            "real_candidates": sum(1 for e in events if not e["likely_noise"]),
            "note": "cylinders assume KnockIgnEvent is a per-cylinder bitmask (tentative); "
                    "retard_deg = max(IgnFromTable - IgnitionAngle) over the event + 0.3 s"}


# ------------------------------------------------------------ check engine
CEL_KNOCK_BIT = 0x80  # seen only right after knock retard (2 of 2 cases, fw 2.176)
CEL_BITS = {0x80: "knock (inferred)"}


def cel_events(log):
    """Spans where ``CheckEngineCode`` is non-zero, with the bits decoded where
    known (only 0x80 = knock so far; other bits are reported raw)."""
    rows = _rows(log)
    if rows and "CheckEngineCode" not in rows[0]:
        raise ValueError("log has no CheckEngineCode channel (needs emublog2mlv >= 1.5.0)")
    out, cur = [], None
    for i, r in enumerate(rows):
        code = int(r["CheckEngineCode"])
        if code and cur and code == cur["code"] and r["Time"] - rows[cur["_last"]]["Time"] < 0.5:
            cur["_last"] = i
            continue
        if cur:
            cur["t_end"] = round(rows[cur.pop("_last")]["Time"], 3)
            out.append(cur)
            cur = None
        if code:
            cur = {"t_start": round(r["Time"], 3), "code": code,
                   "bits": [CEL_BITS.get(1 << b, f"bit{b} (unknown)")
                            for b in range(8) if code >> b & 1],
                   "rpm": round(r["RPM"]), "map": round(r["MAP"]),
                   "clt": r.get("CLT"), "battery_v": round(r.get("BatteryVoltage", 0), 2),
                   "_last": i}
    if cur:
        cur["t_end"] = round(rows[cur.pop("_last")]["Time"], 3)
        out.append(cur)
    return {"events": out, "known_bits": {hex(k): v for k, v in CEL_BITS.items()}}


# ------------------------------------------------------------ trigger / sync
def _rpm_anomalies(rows, jump=800, back=300, saw_rpm=250, saw_n=4):
    """One-sample RPM spikes, drops to 0 while running, and saw-tooth runs."""
    out = []
    for i in range(1, len(rows) - 1):
        p, c, n = rows[i - 1]["RPM"], rows[i]["RPM"], rows[i + 1]["RPM"]
        if abs(c - p) > jump and abs(n - p) < back:
            out.append({"t": round(rows[i]["Time"], 3), "kind": "spike",
                        "rpm": [round(p), round(c), round(n)]})
        elif p > 500 and c == 0 and n > 500:
            out.append({"t": round(rows[i]["Time"], 3), "kind": "drop_to_zero",
                        "rpm": [round(p), round(c), round(n)]})
    # saw-tooth: >= saw_n consecutive sign flips with steps > saw_rpm
    i = 1
    while i < len(rows) - 1:
        k = i
        while k < len(rows) - 1:
            d1 = rows[k]["RPM"] - rows[k - 1]["RPM"]
            d2 = rows[k + 1]["RPM"] - rows[k]["RPM"]
            if abs(d1) > saw_rpm and abs(d2) > saw_rpm and (d1 > 0) != (d2 > 0):
                k += 1
            else:
                break
        if k - i >= saw_n:
            seg = rows[i - 1:k + 1]
            out.append({"t": round(rows[i]["Time"], 3), "t_end": round(rows[k]["Time"], 3),
                        "kind": "saw_tooth", "flips": k - i,
                        "rpm_min": round(min(r["RPM"] for r in seg)),
                        "rpm_max": round(max(r["RPM"] for r in seg)),
                        "tps": round(rows[i].get("TPS", 0)), "map": round(rows[i]["MAP"])})
        i = k + 1
    return sorted(out, key=lambda e: e["t"])


def _tooth_errors(rows, run, min_rpm, near=1, gap_s=1.0, gap_skip_dt=0.5, gap_skip_s=1.5):
    """Lost / extra crank teeth show up as the cam edge landing on the "wrong"
    tooth: the crank tooth counter is off, so ``CamSyncTooth`` jumps far from
    its usual value (normal jitter is +-1 tooth).  Groups such samples
    (RPM > ``min_rpm``) into events."""
    if not run:
        return {"normal_teeth": [], "events": [], "samples": 0}
    cnt = {}
    for r in run:
        cnt[int(r["CamSyncTooth"])] = cnt.get(int(r["CamSyncTooth"]), 0) + 1
    mode = max(cnt, key=cnt.get)
    normal = {t for t in cnt if abs(t - mode) <= near}
    # after a gap in the log the ECU logger fills the first ~1 s with linear
    # ramps (RPM +200 per row, CamSyncTooth 1, 2, 4, 5 ...) - not real data
    after_gap = set()
    for i in range(1, len(rows)):
        if rows[i]["Time"] - rows[i - 1]["Time"] > gap_skip_dt:
            t0 = rows[i]["Time"]
            j = i
            while j < len(rows) and rows[j]["Time"] - t0 <= gap_skip_s:
                after_gap.add(id(rows[j])); j += 1
    bad = [r for r in run if r["RPM"] > min_rpm and id(r) not in after_gap
           and int(r["CamSyncTooth"]) not in normal]
    events = []
    for r in bad:
        if events and r["Time"] - events[-1]["t_end"] <= gap_s:
            e = events[-1]
            e["t_end"] = round(r["Time"], 3); e["samples"] += 1
            e["teeth"] = sorted(set(e["teeth"]) | {int(r["CamSyncTooth"])})
            e["rpm_max"] = max(e["rpm_max"], round(r["RPM"]))
        else:
            events.append({"t": round(r["Time"], 3), "t_end": round(r["Time"], 3),
                           "samples": 1, "teeth": [int(r["CamSyncTooth"])],
                           "rpm": round(r["RPM"]), "rpm_max": round(r["RPM"]),
                           "map": round(r["MAP"])})
    return {"normal_teeth": sorted(normal), "samples": len(bad), "events": events}


def trigger_check(log, rpm_bands=(0, 1200, 2500, 4000, 20000), min_rpm=600):
    """Trigger / sync health from a normal log (no trigger scope needed).

    * ``sync_losses`` — ``TriggerSyncStatus`` dropping below full sync (2)
      while RPM > ``min_rpm`` (below that it is just the engine stopping), and
      ``ecu_restart_while_running`` — ``ECUState`` falling back to 1 with the
      engine turning (ECU reset or hard sync loss; the ECU re-enters
      afterstart and restarts the wideband heater).
    * ``cam_tooth`` — on which crank tooth the cam edge is seen, per RPM band,
      and how often it flips.  A cam edge that sits on a tooth boundary flips
      between two neighbouring teeth; that is harmless while sync holds, but it
      leaves no margin (VVT / sensor delay can move it further).
    * ``rpm_anomalies`` — one-sample RPM spikes, drops to 0, saw-tooth runs.
      Without sync errors these are usually wheel hop / wheelspin, with them
      trigger noise.
    """
    rows = _rows(log)
    has_sync = bool(rows) and "TriggerSyncStatus" in rows[0]
    res = {"has_sync_channels": has_sync}
    if has_sync:
        losses, synced, prev_state = [], False, None
        for i, r in enumerate(rows):
            st, es = int(r["TriggerSyncStatus"]), int(r.get("ECUState", 0))
            if st == 2:
                synced = True
            elif synced and r["RPM"] > min_rpm:
                # below min_rpm it is just the engine stopping
                losses.append({"t": round(r["Time"], 3), "kind": "sync_loss",
                               "sync_status": st, "ecu_state": es, "rpm": round(r["RPM"])})
            if r["RPM"] == 0:
                synced = False  # engine stopped: next start is a new sync
            if prev_state in (3, 4) and es < prev_state and es != 2 and r["RPM"] > min_rpm:
                # ECU decided the engine had stopped while it was running: it
                # re-enters afterstart and restarts the wideband heater (lambda
                # reads 1.008 for ~25 s afterwards) - a reset or a hard sync loss
                after = [x for x in rows[i:i + 60] if x["Time"] - r["Time"] <= 2.0]
                wb_restart = sum(1 for x in after if abs(x.get("Lambda", 0) - WB_NOT_READY) < 0.0015) > len(after) // 2
                losses.append({"t": round(r["Time"], 3), "kind": "ecu_restart_while_running",
                               "ecu_state": es, "from_state": prev_state,
                               "rpm": round(r["RPM"]), "map": round(r["MAP"]),
                               "tps": round(r.get("TPS", 0)),
                               "battery_v": round(r.get("BatteryVoltage", 0), 2),
                               "wideband_restarted": wb_restart})
            prev_state = es
        res["sync_losses"] = losses
        first = next((r for r in rows if int(r["TriggerSyncStatus"]) == 2), None)
        res["first_full_sync"] = ({"t": round(first["Time"], 3), "rpm": round(first["RPM"])}
                                  if first else None)
        bands = []
        run = [r for r in rows if int(r["TriggerSyncStatus"]) == 2 and r["RPM"] > 300]
        for lo, hi in zip(rpm_bands, rpm_bands[1:]):
            seg = [r for r in run if lo <= r["RPM"] < hi]
            if not seg:
                continue
            cnt = {}
            for r in seg:
                cnt[int(r["CamSyncTooth"])] = cnt.get(int(r["CamSyncTooth"]), 0) + 1
            flips = sum(1 for a, b in zip(seg, seg[1:])
                        if a["CamSyncTooth"] != b["CamSyncTooth"])
            bands.append({"rpm_from": lo, "rpm_to": hi, "samples": len(seg),
                          "teeth": dict(sorted(cnt.items())), "flips": flips})
        teeth = sorted({t for b in bands for t in b["teeth"]})
        res["cam_tooth"] = {"bands": bands, "teeth_seen": teeth,
                            "on_boundary": len(teeth) > 1}
        res["tooth_errors"] = _tooth_errors(rows, run, min_rpm)
    res["rpm_anomalies"] = _rpm_anomalies(rows)
    if has_sync:
        te = res["tooth_errors"]["events"]
        if res["sync_losses"]:
            res["verdict"] = "sync lost / ECU restarted while running - check trigger wiring, sensors, grounds"
        elif te:
            res["verdict"] = ("cam edge seen on the wrong crank tooth while running (lost / extra "
                              "teeth) - check trigger signal; sync held")
        else:
            res["verdict"] = "no sync loss, no tooth errors; RPM anomalies (if any) are mechanical (wheel hop / spin)"
    else:
        res["verdict"] = "no sync channels in this log: only RPM anomalies checked"
    return res


# ------------------------------------------------------------ warm-up / idle
def _median(xs):
    xs = sorted(xs)
    n = len(xs)
    return None if not n else (xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2)


def warmup_idle(log, clt_step=5, max_tps=2.0, min_samples=20, lag_s=0.1):
    """Idle behaviour per coolant-temperature band (TPS <= ``max_tps``).

    Per band (medians): RPM vs ``IdleTarget``, lambda vs target (wideband
    warm-up and overrun cut removed), ``WarmupEnrich`` / ``AfterstartEnrich``,
    ignition vs ``IgnFromTable`` (``idle_ign_corr`` < 0 = idle control pulling
    timing, i.e. too much idle air), and ``warmup_suggest`` =
    WarmupEnrich x lambda / target - what the warm-up enrichment would be for
    the target lambda *if* everything else stayed the same (a hint, not a
    value to paste: afterstart, IAT correction and idle control interact).
    """
    rows = _rows(log)
    times = [r["Time"] for r in rows]
    wb = wideband_not_ready(rows)
    bands = {}
    for i, r in enumerate(rows):
        if r["RPM"] < 300 or r.get("TPS", 0) > max_tps or r.get("InjectorsPW", 1) <= 0.05:
            continue
        b = int(r["CLT"] // clt_step) * clt_step
        d = bands.setdefault(b, {"rpm": [], "tgt_rpm": [], "lam": [], "lam_t": [],
                                  "warm": [], "aft": [], "ign": [], "ign_tbl": [], "map": []})
        d["rpm"].append(r["RPM"]); d["tgt_rpm"].append(r.get("IdleTarget", 0))
        d["warm"].append(r.get("WarmupEnrich", 100)); d["aft"].append(r.get("AfterstartEnrich", 100))
        d["ign"].append(r["IgnitionAngle"]); d["ign_tbl"].append(r.get("IgnFromTable", r["IgnitionAngle"]))
        d["map"].append(r["MAP"])
        j = _lagged_index(times, i, lag_s)
        if not (wb[i] or wb[j]) and 0.5 <= rows[j]["Lambda"] <= 1.85:
            d["lam"].append(rows[j]["Lambda"]); d["lam_t"].append(r.get("LambdaTarget", 0))
    out = []
    for b in sorted(bands):
        d = bands[b]
        if len(d["rpm"]) < min_samples:
            continue
        lam, lt = _median(d["lam"]), _median(d["lam_t"])
        warm = _median(d["warm"])
        e = {"clt_from": b, "clt_to": b + clt_step, "samples": len(d["rpm"]),
             "rpm": round(_median(d["rpm"])), "idle_target": round(_median(d["tgt_rpm"])),
             "map": round(_median(d["map"])),
             "ign": _median(d["ign"]), "ign_table": _median(d["ign_tbl"]),
             "idle_ign_corr": round(_median(d["ign"]) - _median(d["ign_tbl"]), 1),
             "warmup_enrich": warm, "afterstart_enrich": _median(d["aft"]),
             "lambda_samples": len(d["lam"])}
        if len(d["lam"]) >= min_samples and lt:
            e.update({"lambda": round(lam, 3), "target": round(lt, 3),
                      "err_pct": round((lam / lt - 1) * 100, 1),
                      "warmup_suggest": round(warm * lam / lt) if warm > 100 else None})
        out.append(e)
    return {"bands": out,
            "note": "err_pct < 0 = richer than target; idle_ign_corr < 0 = idle "
                    "ignition control retarding to hold RPM (too much idle air)"}


def _wb_ready(rows, wb, s, k, lead_s=2.0):
    """Seconds from rows[s] until the wideband gives live readings: the end of a
    not-ready run that begins within ``lead_s`` of the start (None if it never
    did within the run)."""
    t0 = rows[s]["Time"]
    m = s
    while m <= k and not wb[m] and rows[m]["Time"] - t0 <= lead_s:
        m += 1
    if m > k or not wb[m]:
        return 0.0 if m > s else None
    while m <= k and wb[m]:
        m += 1
    return round(rows[m]["Time"] - t0, 1) if m <= k else None


def starts(log, stall_window_s=2.0):
    """Every engine start: cranking time (ECUState 2), time to full sync,
    afterstart phase, when the wideband became ready, and how the run ended.

    ``end`` is ``"failed_start"`` (cranked, never ran), ``"ecu_reset_or_sync_loss"``
    (ECUState fell to 1 while the engine was still turning), ``"stall?"`` (RPM was
    falling for ``stall_window_s`` before it stopped - key-off cuts fuel and
    RPM drops from a steady value) or ``"key_off?"``.
    """
    rows = _rows(log)
    if rows and "ECUState" not in rows[0]:
        raise ValueError("log has no ECUState channel (needs emublog2mlv >= 1.5.0)")
    wb = wideband_not_ready(rows)
    out, i, n = [], 0, len(rows)
    while i < n:
        # a start = leaving state 1 (normally into 2 = cranking; straight into
        # 3/4 after a log gap or when the ECU restarts with the engine turning)
        if int(rows[i]["ECUState"]) == 1 or (i and int(rows[i - 1]["ECUState"]) != 1):
            i += 1
            continue
        s = i
        k = s
        while k + 1 < n and int(rows[k + 1]["ECUState"]) != 1:
            k += 1
        seg = rows[s:k + 1]
        t0 = rows[s]["Time"]
        first = lambda cond: next((round(r["Time"] - t0, 2) for r in seg if cond(r)), None)
        t_run = first(lambda r: int(r["ECUState"]) >= 3)
        e = {"t": round(t0, 2),
             "kind": ("restart_while_running" if rows[s]["RPM"] > 600 else
                      "start" if int(rows[s]["ECUState"]) == 2 else "start_no_cranking_logged"),
             "clt": rows[s].get("CLT"), "iat": rows[s].get("IAT"),
             "battery_min_v": round(min(r.get("BatteryVoltage", 0) for r in seg), 2),
             "crank_s": t_run, "full_sync_s": first(lambda r: int(r["TriggerSyncStatus"]) == 2),
             "afterstart_end_s": first(lambda r: int(r["ECUState"]) == 4),
             "wideband_ready_s": _wb_ready(rows, wb, s, k),
             "run_s": round(rows[k]["Time"] - t0, 1),
             "peak_rpm": round(max(r["RPM"] for r in seg))}
        if t_run is None:
            e["end"] = "failed_start"
        else:
            running = [r for r in seg if r["RPM"] > 300]
            last = running[-1] if running else seg[-1]
            win = [r for r in running if last["Time"] - stall_window_s <= r["Time"]]
            falling = (len(win) >= 5 and win[0]["RPM"] - last["RPM"] > 300
                       and all(b["RPM"] <= a["RPM"] + 60 for a, b in zip(win, win[1:])))
            nxt = rows[k + 1] if k + 1 < n else None
            if nxt is not None and nxt["RPM"] > 600:
                e["end"] = "ecu_reset_or_sync_loss"  # ECUState -> 1 with the engine turning
            else:
                e["end"] = "stall?" if falling else "key_off?"
            e["rpm_before_end"] = round(win[0]["RPM"]) if win else None
        out.append(e)
        i = k + 1
    return {"starts": out}


# --------------------------------------------------------------- limiter
def limiter_events(log, tune_path=None):
    """Spans where a rev limiter is (probably) cutting — by the tune's limits
    (main + enabled temperature protections, evaluated per sample) if
    ``tune_path`` is given, plus full-throttle RPM plateaus (launch control,
    flat shift, unknown limits).  ``detector`` says which one fired.  Lambda inside
    them is unreliable (spark cut pushes unburnt air past the wideband)."""
    rows = _rows(log)
    limit = rev_limits_from_tune(tune_path) if tune_path else None
    mask = limiter_mask(rows, limit_rpm=limit)
    events, cur = [], None
    for i, m in enumerate(mask):
        if m and cur is None:
            cur = [i, i]
        elif m:
            cur[1] = i
        elif cur is not None:
            events.append(cur)
            cur = None
    if cur is not None:
        events.append(cur)
    out = []
    for a, b in events:
        seg = rows[a:b + 1]
        lam = [r["Lambda"] for r in seg]
        top = max(seg, key=lambda r: r["RPM"])
        eff = _sample_limit(top, limit)
        out.append({
            "t_start": round(rows[a]["Time"], 3), "t_end": round(rows[b]["Time"], 3),
            "detector": "tune_limit" if eff is not None and top["RPM"] >= eff - 200 else "rpm_plateau",
            "limit_rpm": eff,
            "clt_at_peak": top.get("CLT"),
            "rpm_min": round(min(r["RPM"] for r in seg)),
            "rpm_max": round(max(r["RPM"] for r in seg)),
            "map_max": round(max(r["MAP"] for r in seg)),
            "lambda_max": max(lam), "lambda_min": min(lam),
        })
    confirmed = [e for e in out if e["detector"] == "tune_limit"]
    other = [e for e in out if e["detector"] != "tune_limit"]
    if limit is None:  # no tune: plateaus are the only evidence
        return {"limit_rpm": None, "events": other, "unconfirmed": [],
                "note": "no tune given: events are full-throttle RPM plateaus (suspected limiter)"}
    return {"limit_rpm": limit, "events": confirmed, "unconfirmed": other,
            "note": "events = RPM reached the tune's effective limit; unconfirmed = "
                    "full-throttle RPM plateaus below it (launch control, flat shift, "
                    "clutch slip / wheelspin) - excluded from VE analysis anyway"}
