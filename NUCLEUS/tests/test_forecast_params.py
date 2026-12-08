"""Seasonality / Changepoint Scale / Changepoint Range for every method."""
import io
import json
import os
import warnings

import numpy as np
import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import analytics_db
import forecasting as fc
import settings_store
import translations

warnings.filterwarnings("ignore")
METHODS = [m for m in fc.available_methods() if m != fc.AUTO_METHOD]
P = fc.ForecastParams


def _bent(n=240, seed=0):
    """Slow trend that turns steep at 70% of the history, weekly cycle, noise."""
    rng = np.random.default_rng(seed)
    t = np.arange(n)
    knee = int(n * 0.7)
    y = (100 + np.where(t < knee, 0.2 * t, 0.2 * knee + 1.2 * (t - knee))
         + 6 * np.sin(2 * np.pi * t / 7) + rng.normal(0, 2, n))
    return pd.Series(y, index=pd.date_range("2025-01-01", periods=n, freq="D"))


def _end(method, params, horizon=30):
    return fc.forecast(_bent(), horizon, method, freq="D", params=params).forecast.iloc[-1]


# ----------------------------- the parameters ------------------------------ #
def test_defaults_and_validation():
    p = P()
    assert (p.seasonality, p.changepoint_scale, p.changepoint_range) == ("auto", 0.05, 0.8)
    assert p.is_default and p.flexibility == 1.0
    assert P(changepoint_scale=9).changepoint_scale == fc.CP_SCALE_MAX
    assert P(changepoint_range=0.1).changepoint_range == fc.CP_RANGE_MIN
    assert P(seasonality="Additive").seasonality == "additive"
    with pytest.raises(ValueError):
        P(seasonality="weekly")


# ----------------------------- every method reacts ------------------------- #
@pytest.mark.parametrize("method", METHODS)
def test_changepoint_scale_changes_every_method(method):
    assert abs(_end(method, P(changepoint_scale=0.001)) - _end(method, P(changepoint_scale=0.5))) > 1


@pytest.mark.parametrize("method", METHODS)
def test_changepoint_range_changes_every_method(method):
    assert abs(_end(method, P(changepoint_range=0.5)) - _end(method, P(changepoint_range=0.95))) > 0.5


@pytest.mark.parametrize("method", METHODS)
def test_seasonality_changes_every_method(method):
    ends = {m: _end(method, P(seasonality=m)) for m in ("none", "additive", "multiplicative")}
    assert len({round(v, 3) for v in ends.values()}) >= 2


@pytest.mark.parametrize("method", METHODS)
def test_seasonality_off_removes_the_weekly_cycle(method):
    on = fc.forecast(_bent(), 28, method, freq="D", params=P(seasonality="additive")).forecast
    off = fc.forecast(_bent(), 28, method, freq="D", params=P(seasonality="none")).forecast
    wiggle = lambda s: float(np.std(np.diff(s.to_numpy(), 2)))       # noqa: E731
    assert wiggle(off) < wiggle(on)


def test_stiff_trend_is_a_straight_line_flexible_follows_the_bend():
    s = _bent()
    stiff = fc.forecast(s, 30, "Linear Regression", params=P(changepoint_scale=0.001,
                                                             seasonality="none"))
    flex = fc.forecast(s, 30, "Linear Regression", params=P(changepoint_scale=0.5,
                                                            seasonality="none"))
    slope = lambda r: (r.forecast.iloc[-1] - r.forecast.iloc[0]) / 29     # noqa: E731
    assert slope(stiff) < 0.8 < slope(flex)            # true final slope is 1.2


def test_range_limits_where_changes_are_detected():
    # The bend is at 70%: a 0.5 range cannot place a changepoint there.
    s = _bent()
    narrow = fc.forecast(s, 30, "Linear Regression", params=P(changepoint_range=0.5,
                                                              seasonality="none"))
    wide = fc.forecast(s, 30, "Linear Regression", params=P(changepoint_range=0.95,
                                                            seasonality="none"))
    assert wide.meta["changepoints"] == narrow.meta["changepoints"]
    assert abs(wide.forecast.iloc[-1] - 255) < abs(narrow.forecast.iloc[-1] - 255)


def test_multiplicative_on_non_positive_data_falls_back_with_a_note():
    s = _bent() - 150                                   # crosses zero
    r = fc.forecast(s, 14, "Linear Regression", params=P(seasonality="multiplicative"))
    assert r.meta["seasonality"] == "additive" and "additive" in r.notes


def test_short_history_skips_requested_seasonality_with_a_note():
    s = _bent(n=10)
    r = fc.forecast(s, 5, "Linear Regression", params=P(seasonality="additive"))
    assert r.meta["seasonality"] == "none" and "two seasonal cycles" in r.notes


# ----------------------------- Auto (Best Fit) ----------------------------- #
def test_auto_backtests_every_candidate_with_the_same_settings(monkeypatch):
    seen = []
    real = fc._backtest_error

    def spy(method, series, freq, test_frac=0.2, params=fc.DEFAULT_PARAMS):
        seen.append((method, params))
        return real(method, series, freq, test_frac, params)

    monkeypatch.setattr(fc, "_backtest_error", spy)
    params = P(seasonality="multiplicative", changepoint_scale=0.3, changepoint_range=0.9)
    res = fc.forecast(_bent(), 30, fc.AUTO_METHOD, params=params)
    assert {m for m, _ in seen} == set(METHODS)
    assert {p for _, p in seen} == {params}
    assert res.meta["params"] == params.as_dict()
    best = res.meta["auto_choice"]
    assert res.meta["backtest_mape"] == min(res.meta["auto_scores"].values())
    assert res.meta["backtest_mape"] == res.meta["auto_scores"][best]


def test_manual_method_mape_uses_the_same_settings():
    params = P(changepoint_scale=0.5)
    res = fc.forecast(_bent(), 30, "Linear Regression", params=params)
    assert res.meta["backtest_mape"] == pytest.approx(
        fc._backtest_error("Linear Regression", _bent(), "D", params=params))


# ------------------------------ in the app -------------------------------- #
APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")
STREAMS = {"compute_storage": ("compute", "storage", "cst"),
           "compute_vm": ("compute", "vm", "cvm"),
           "network": ("network", None, "net"),
           "facility": ("facility", None, "fac")}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    db = str(tmp_path / "nucleus_database.db")
    monkeypatch.setenv("NUCLEUS_DB_PATH", db)
    settings = str(tmp_path / "settings.json")
    with open(settings, "w", encoding="utf-8") as fh:
        json.dump({"forecasting": {"default_model": "Linear Regression"},
                   "data": {"source": "upload"}}, fh)
    monkeypatch.setattr(settings_store.SettingsStore.__init__, "__defaults__", (settings,))
    monkeypatch.setattr(st, "segmented_control",
                        lambda label, options, key=None, **kw: st.session_state.get(key))
    st.cache_resource.clear()
    s = _bent()
    frame = pd.DataFrame({"ds": s.index.strftime("%Y-%m-%d"), "Load_Pct": s.to_numpy() / 4})
    adb = analytics_db.AnalyticsDB(db)
    for stream in STREAMS:
        adb.upsert(stream, frame)
    return adb


def _open(stream, lang=None):
    base, sub, p = STREAMS[stream]
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.session_state["stream_select"] = translations.t(f"stream.{base}", "EN")
    if sub:
        at.session_state["_compute_sub"] = sub
    at.query_params["mode"] = "analytics"
    at.run()
    at.sidebar.multiselect(key=f"{p}_device").set_value(["All_Devices"]).run()
    at.sidebar.multiselect(key=f"{p}_metric").set_value(["Load_Pct"]).run()
    assert not at.exception, at.exception
    return at, p


def _snapshot(at):
    spec = at.get("plotly_chart")[0].proto.spec
    kpis = {m.label: m.value for m in at.metric}
    insight = " ".join(e.value for e in list(at.success) + list(at.warning) + list(at.error)
                       if "Analysis" in e.value or "Analisis" in e.value)
    mape = " ".join(i.value for i in at.info if "MAPE" in i.value)
    return spec, kpis, insight, mape


@pytest.mark.parametrize("stream", list(STREAMS))
def test_expander_with_three_controls_in_every_stream(env, stream):
    at, p = _open(stream)
    assert any(e.label == "Advanced Forecasting Settings" for e in at.sidebar.expander)
    assert at.sidebar.selectbox(key=f"{p}_seasonality").value == "Auto (model default)"
    assert at.sidebar.select_slider(key=f"{p}_cp_scale").value == 0.05
    assert at.sidebar.select_slider(key=f"{p}_cp_range").value == 0.8


@pytest.mark.parametrize("method", ["Linear Regression", fc.AUTO_METHOD])
def test_changing_settings_updates_chart_kpis_mape_and_insight(env, method):
    at, p = _open("compute_storage")
    at.sidebar.selectbox(key=f"{p}_method").select(method).run()
    before = _snapshot(at)
    at.sidebar.select_slider(key=f"{p}_cp_scale").set_value(0.5).run()
    at.sidebar.selectbox(key=f"{p}_seasonality").select("Off").run()
    assert not at.exception, at.exception
    after = _snapshot(at)
    assert after[0] != before[0]                          # chart
    assert after[1] != before[1]                          # highlight cards
    assert after[3] != before[3]                          # MAPE message
    assert "Custom settings applied to every model: seasonality off, changepoint scale 0.5" in after[2]
    assert "Custom settings" not in before[2]


def test_settings_are_kept_per_stream(env):
    at, p = _open("compute_storage")
    at.sidebar.select_slider(key="cst_cp_scale").set_value(0.3).run()
    at.session_state["stream_select"] = translations.t("stream.network", "EN")
    at.run()
    assert at.sidebar.select_slider(key="net_cp_scale").value == 0.05
    at.sidebar.select_slider(key="net_cp_range").set_value(0.9).run()
    at.session_state["stream_select"] = translations.t("stream.compute", "EN")
    at.run()
    assert at.sidebar.select_slider(key="cst_cp_scale").value == 0.3
    assert at.sidebar.select_slider(key="cst_cp_range").value == 0.8
    assert at.session_state["_flt_net_cp_range"] == 0.9


def test_language_switch_keeps_settings_and_stream(env):
    at, p = _open("compute_vm")
    at.sidebar.selectbox(key=f"{p}_seasonality").select("Multiplicative").run()
    at.sidebar.select_slider(key=f"{p}_cp_range").set_value(0.9).run()
    at.selectbox(key="lang_select").select("ID").run()
    assert not at.exception, at.exception
    assert at.sidebar.selectbox(key=f"{p}_seasonality").value == "Multiplikatif"
    assert at.sidebar.select_slider(key=f"{p}_cp_range").value == 0.9
    assert at.session_state["_active_stream"] == "compute_vm"
    insight = _snapshot(at)[2]
    assert "Pengaturan khusus diterapkan ke semua model: musiman multiplikatif, rentang changepoint 90%" in insight


def test_excel_export_records_the_settings(env):
    from openpyxl import load_workbook
    at, p = _open("facility")
    at.sidebar.select_slider(key=f"{p}_cp_scale").set_value(0.2).run()
    wb = load_workbook(io.BytesIO(at.session_state[f"_flt_{p}_xlsx_cache"][1]))
    rows = {r[0].value: r[1].value for r in wb["Summary & Metadata"].iter_rows() if r[0].value}
    assert rows["Seasonality"] == "auto"
    assert rows["Changepoint scale"] == 0.2 and rows["Changepoint range"] == 0.8
