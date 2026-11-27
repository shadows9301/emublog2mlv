"""Tests for the .emub reader and the tuning analysis helpers."""
import os

import pytest

from emublog2mlv import analysis, tune

HERE = os.path.dirname(os.path.abspath(__file__))
SAMPLE = os.path.join(HERE, "..", "examples", "sample_cruise.emublog")
TUNE = os.path.join(HERE, "fixtures", "mini_tune.emub")   # synthetic, not a real car


def test_read_tune_tables_and_scales():
    t = tune.read_tune(TUNE)
    assert t["version"] == "2.176"
    ve = tune.get_table(t, "veTable")
    assert len(ve["values"]) == 20 and len(ve["values"][0]) == 16
    assert ve["values"][0][0] == pytest.approx(60.0)          # u12 / 10
    assert ve["values"][5][3] == pytest.approx(63.0)
    ign = tune.get_table(t, "ignTable")
    assert ign["values"][0][0] == pytest.approx(-2.0)         # signed byte / 2
    assert ign["values"][1][0] == pytest.approx(20.0)
    lam = tune.get_table(t, "lambdaTable")
    assert lam["values"][0][0] == pytest.approx(0.95)
    assert tune.key_settings(t)["revLimit"] == 7600


def test_interpolate_midpoint_and_clamp():
    ve = tune.get_table(tune.read_tune(TUNE), "veTable")
    assert tune.interpolate(ve, 1000, 25) == pytest.approx(60.5)   # between col 0 and 1
    assert tune.interpolate(ve, 99999, 9999) == pytest.approx(75.0)


def test_soft_limit_from_tune():
    assert analysis.soft_limit_from_tune(TUNE) == 7600


def test_lambda_table_on_sample():
    res = analysis.lambda_table(SAMPLE)
    st = res["filter_stats"]
    assert st["total"] == 750
    assert 0 < st["used"] <= st["total"]
    trusted = [c for c in res["cells"] if c["trusted"]]
    assert trusted, "cruise sample should fill at least one cell"
    for c in trusted:
        assert 0.6 < c["lambda"] < 1.4
        assert c["err_pct"] == pytest.approx((c["lambda"] / c["target"] - 1) * 100, abs=1.0)


def test_unknown_filter_rejected():
    with pytest.raises(KeyError):
        analysis.lambda_table(SAMPLE, filters={"nope": 1})


def test_ve_corrections_direction():
    res = analysis.ve_corrections(SAMPLE, TUNE, min_samples=5)
    sug = [c for c in res["cells"] if c["suggested_ve"] is not None]
    assert sug
    for c in sug:
        # lean (err > 0) -> more VE, rich -> less VE
        assert (c["suggested_ve"] - c["logged_ve"]) * c["err_pct"] >= -1e-9
        assert abs(c["change_pct"]) <= res["max_change_pct"] + 1e-9


def _row(t, **kw):
    base = {"Time": t, "RPM": 3000, "MAP": 100, "TPS": 50, "Lambda": 0.9,
            "LambdaTarget": 0.9, "IgnitionAngle": 20.0, "KnockLevel": 0.0,
            "KnockEngineNoise": 1.5, "KnockIgnEvent": 0, "InjectorsPW": 3.0,
            "CLT": 85, "AccelEnrichment": 0, "VE": 70.0}
    base.update(kw)
    return base


def test_knock_events_grouping_and_retard():
    rows = [_row(i * 0.04) for i in range(50)]
    for i in (20, 21, 22):
        rows[i].update(KnockLevel=1.2, KnockIgnEvent=0b101010, MAP=200, TPS=100)
    rows[23]["IgnitionAngle"] = 14.0
    res = analysis.knock_events(rows)
    assert len(res["events"]) == 1
    e = res["events"][0]
    assert e["retard_deg"] == pytest.approx(6.0)
    assert e["cylinders"] == [2, 4, 6]
    assert e["likely_noise"] is False


def test_limiter_events_by_tune_limit():
    rows = [_row(i * 0.04, TPS=100, RPM=6000 + i * 40) for i in range(60)]
    res = analysis.limiter_events(rows, TUNE)
    assert res["limit_rpm"]["main"] == 7600
    assert res["events"][0]["detector"] == "tune_limit"
    assert res["events"] and res["events"][0]["rpm_max"] >= 7400


def test_rev_limits_protection_applies_only_when_hot():
    lim = analysis.rev_limits_from_tune(TUNE)
    assert lim["main"] == 7600
    assert [p["name"] for p in lim["protections"]] == ["highCLT"]
    assert analysis._sample_limit({"CLT": 90}, lim) == 7600
    assert analysis._sample_limit({"CLT": 110}, lim) == 5700


def test_limiter_hot_engine_uses_protection_limit():
    hot = [_row(i * 0.04, TPS=100, CLT=110, RPM=5000 + i * 20) for i in range(60)]
    res = analysis.limiter_events(hot, TUNE)
    assert res["events"] and res["events"][0]["limit_rpm"] == 5700
    cold = [dict(r, CLT=90) for r in hot]
    res = analysis.limiter_events(cold, TUNE)
    assert res["events"] == []


def test_limiter_plateau_without_tune():
    rows = [_row(i * 0.04, TPS=100, RPM=4000 + i * 50) for i in range(30)]
    rows += [_row(1.2 + i * 0.04, TPS=100, RPM=5300 + (i % 3) * 60) for i in range(30)]
    res = analysis.limiter_events(rows)
    assert res["events"] and res["events"][0]["detector"] == "rpm_plateau"
