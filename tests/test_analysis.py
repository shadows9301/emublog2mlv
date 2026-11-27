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


def test_knock_retard_vs_table_and_cel():
    rows = [_row(i * 0.04, IgnFromTable=24.5, IgnitionAngle=24.5, MAP=40, TPS=10,
                 CheckEngineCode=0) for i in range(60)]
    rows[20].update(KnockLevel=1.0, KnockIgnEvent=8)
    for i in range(21, 40):  # tip-in: table drops 4 deg, knock retard 4 more
        rows[i].update(IgnFromTable=20.5, IgnitionAngle=16.5, MAP=95)
    for i in range(26, 50):
        rows[i]["CheckEngineCode"] = 0x80
    e = analysis.knock_events(rows)["events"][0]
    assert e["retard_deg"] == pytest.approx(4.0)  # not 8 (24.5 - 16.5)
    assert e["cel_knock"] is True and e["ecu_retarded"] is True
    assert e["likely_noise"] is False  # light load, but the ECU acted on it
    cel = analysis.cel_events(rows)["events"]
    assert len(cel) == 1 and cel[0]["code"] == 0x80 and cel[0]["bits"] == ["knock (inferred)"]


def _trow(t, rpm, sync=2, state=4, tooth=49):
    return _row(t, RPM=rpm, TriggerSyncStatus=sync, ECUState=state, CamSyncTooth=tooth)


def test_trigger_check_sync_loss_and_cam_tooth():
    rows = [_trow(0, 0, 0, 1), _trow(0.04, 200, 1, 2), _trow(0.08, 250, 2, 2)]
    rows += [_trow(0.12 + i * 0.04, 900, tooth=49 + (i % 5 == 0)) for i in range(50)]
    rows += [_trow(2.2, 900, sync=1, state=2)]
    rows += [_trow(2.24 + i * 0.04, 900) for i in range(10)]
    res = analysis.trigger_check(rows)
    assert res["first_full_sync"]["rpm"] == 250
    assert len([x for x in res["sync_losses"] if "sync_status" in x]) == 1
    assert res["cam_tooth"]["teeth_seen"] == [49, 50] and res["cam_tooth"]["on_boundary"]
    assert res["verdict"].startswith("sync lost")


def test_trigger_check_rpm_anomalies():
    rows = [_row(i * 0.04, RPM=3000) for i in range(40)]
    rows[10]["RPM"] = 4500                      # spike
    for i in range(20, 27):                     # saw-tooth
        rows[i]["RPM"] = 3000 + (400 if i % 2 else -400)
    kinds = [a["kind"] for a in analysis.trigger_check(rows)["rpm_anomalies"]]
    assert "spike" in kinds and "saw_tooth" in kinds
    assert analysis.trigger_check(rows)["has_sync_channels"] is False


def test_wideband_not_ready_filtered():
    rows = [_row(i * 0.04, Lambda=129 / 128) for i in range(50)]
    rows += [_row(2 + i * 0.04, Lambda=0.95) for i in range(50)]
    nr = analysis.wideband_not_ready(rows)
    assert all(nr[:50]) and not any(nr[50:])
    # a single 1.008 reading while running is a real value
    rows[70]["Lambda"] = 129 / 128
    assert not analysis.wideband_not_ready(rows)[70]


def test_warmup_idle_bands():
    rows = [_row(i * 0.04, TPS=0, RPM=1300, CLT=20 + i // 100, WarmupEnrich=126,
                 AfterstartEnrich=100, IdleTarget=1100, Lambda=0.75, LambdaTarget=0.97,
                 IgnFromTable=18.0, IgnitionAngle=18.0) for i in range(300)]
    b = analysis.warmup_idle(rows)["bands"][0]
    assert b["clt_from"] == 20 and b["err_pct"] == pytest.approx(-22.7, abs=0.1)
    assert b["warmup_suggest"] == round(126 * 0.75 / 0.97)


def _srow(t, rpm, state, sync=2):
    return _row(t, RPM=rpm, ECUState=state, TriggerSyncStatus=sync, TPS=0)


def test_starts_stall_and_key_off():
    rows = [_srow(0, 0, 1, 0)] + [_srow(0.04 + i * 0.04, 170, 2) for i in range(25)]
    rows += [_srow(1.1 + i * 0.04, 1700 - i * 15, 3) for i in range(100)]  # dies
    rows += [_srow(5.2, 0, 1, 0), _srow(6.0, 0, 1, 0)]
    rows += [_srow(6.04 + i * 0.04, 170, 2) for i in range(25)]
    rows += [_srow(7.1 + i * 0.04, 1100, 4) for i in range(100)]          # steady
    rows += [_srow(11.2, 0, 1, 0)]
    rows += [_srow(12 + i * 0.04, 170, 2) for i in range(10)] + [_srow(12.5, 0, 1, 0)]
    st = analysis.starts(rows)["starts"]
    assert [s["end"] for s in st] == ["stall?", "key_off?", "failed_start"]
    assert st[0]["crank_s"] == pytest.approx(1.06, abs=0.05)


def test_ecu_restart_while_running_and_engine_stop():
    rows = [_trow(i * 0.04, 2000) for i in range(30)]
    rows.append(_trow(1.2, 2050, sync=2, state=1))            # ECU drops to key-on
    rows += [_row(1.24 + i * 0.04, RPM=2000, TriggerSyncStatus=2, ECUState=3,
                  CamSyncTooth=49, Lambda=129 / 128) for i in range(40)]
    rows += [_trow(2.9 + i * 0.04, 500 - i * 50, sync=1, state=4) for i in range(10)]  # stopping
    losses = analysis.trigger_check(rows)["sync_losses"]
    kinds = [x["kind"] for x in losses]
    assert kinds == ["ecu_restart_while_running"]
    assert losses[0]["wideband_restarted"] is True


def test_limiter_plateau_ignores_slow_high_gear_pull():
    rows = [_row(i * 0.04, TPS=100, RPM=4400 + i * 4) for i in range(80)]  # +100 rpm/s
    assert analysis.limiter_events(rows)["events"] == []


def test_tooth_errors_from_cam_tooth():
    rows = [_trow(i * 0.04, 2500, tooth=49 + (i % 7 == 0)) for i in range(200)]
    rows[100]["CamSyncTooth"] = 1
    rows[101]["CamSyncTooth"] = 13
    te = analysis.trigger_check(rows)["tooth_errors"]
    assert te["normal_teeth"] == [49, 50]
    assert te["samples"] == 2 and te["events"][0]["teeth"] == [1, 13]
