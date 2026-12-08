"""Monitoring: every chart of the open stream (one per device or usage /
capacity pair), 4 per row, time range from the data, optional forecast."""
import base64
import datetime as dt
import json
import os

import numpy as np
import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import analytics_db
import data_loader
import monitoring
import settings_store
import translations

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "app.py")
STREAMS = {"compute_storage": ("compute", "storage", "mcst"),
           "compute_vm": ("compute", "vm", "mcvm"),
           "network": ("network", None, "mnet"),
           "facility": ("facility", None, "mfac")}
DAYS = pd.date_range("2026-01-01", periods=60, freq="D")


def _long(devices, metrics=("CPU_Usage", "Memory_Usage"), unit="%",
          ifaces=("eth0",), base=40.0):
    rows = []
    for i, day in enumerate(DAYS):
        for d, dev in enumerate(devices):
            for iface in ifaces:
                for k, metric in enumerate(metrics):
                    rows.append([day.strftime("%Y-%m-%d"), dev, iface, metric,
                                 base + d + k * 5 + i % 5, unit])
    return pd.DataFrame(rows, columns=["Timestamp", "Device_Name", "Interface",
                                       "Metric_Name", "Value", "Unit"])


def _storage(arrays, extra=True, days=DAYS):
    """Wide storage file: <array>_Capacity_TB + <array>_Usage_TB per array."""
    data = {"Date": days.strftime("%Y-%m-%d")}
    n = len(days)
    for a, name in enumerate(arrays):
        data[f"GTI_{name}_Capacity_TB"] = np.full(n, 1000.0)
        data[f"GTI_{name}_Usage_TB"] = 700 + a * 10 + np.arange(n) * 3.0
    if extra:
        data["Snapshot_Count"] = np.arange(n) % 7 + 10.0
    return pd.DataFrame(data)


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
    st.cache_data.clear()
    adb = analytics_db.AnalyticsDB(db)
    adb.upsert("network", _long([f"SW-{i}" for i in range(1, 7)], ifaces=("eth0", "eth1")))
    adb.upsert("compute_storage", _storage(["HPE-A", "HPE-B", "Hitachi-A", "NetApp", "Pure1"]))
    adb.upsert("compute_vm", _long(["VM-1", "VM-2"], metrics=("vCPU_Usage",)))
    adb.upsert("facility", _long(["DC-1", "DC-2"], metrics=("Temp",), unit="°C",
                                 ifaces=("—",), base=22.0))
    return adb


def _open(stream, mode="monitoring", **state):
    base, sub, _ = STREAMS[stream]
    at = AppTest.from_file(APP, default_timeout=180)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "viewer"
    at.session_state["stream_select"] = translations.t(f"stream.{base}", "EN")
    if sub:
        at.session_state["_compute_sub"] = sub
    for k, v in state.items():
        at.session_state[k] = v
    at.query_params["mode"] = mode
    at.run()
    assert not at.exception, at.exception
    return at


def _charts(at):
    return [json.loads(c.proto.spec) for c in at.get("plotly_chart")]


def _titles(at):
    return [c["layout"]["title"]["text"].split("<br>")[0] for c in _charts(at)]


def _subtitle(chart):
    return chart["layout"]["title"]["text"].split("<sup>")[1].split("</sup>")[0]


def _values(y):
    """Plotly 6 may encode arrays as {"dtype", "bdata"} (base64)."""
    if isinstance(y, dict) and "bdata" in y:
        return np.frombuffer(base64.b64decode(y["bdata"]), dtype=y["dtype"]).tolist()
    return list(y)


def _no_forecast(at, p):
    at.sidebar.toggle(key=f"{p}_show_fc").set_value(False).run()
    assert not at.exception, at.exception


# ------------------------------ grouping ---------------------------------- #
def test_usage_and_capacity_of_one_entity_share_a_chart():
    df = data_loader.clean_and_aggregate(_storage(["HPE-A", "HPE-B"]))
    groups = monitoring.group_series(df)
    assert [g.title("Other") for g in groups] == ["GTI HPE-A", "GTI HPE-B", "Other"]
    a = groups[0]
    assert [(l.metric, l.label, l.role) for l in a.lines] == [
        ("GTI_HPE-A_Usage_TB", "Usage", "usage"),
        ("GTI_HPE-A_Capacity_TB", "Capacity", "capacity")]
    assert [l.metric for l in groups[2].lines] == ["Snapshot_Count"]


def test_devices_without_pairs_get_one_chart_each():
    df = data_loader.clean_and_aggregate(_long(["SW-1", "SW-2"], ifaces=("eth0", "eth1")))
    groups = monitoring.group_series(df)
    assert [g.title() for g in groups] == ["SW-1", "SW-2"]
    assert [l.label for l in groups[0].lines] == [
        "eth0 · CPU Usage", "eth0 · Memory Usage", "eth1 · CPU Usage", "eth1 · Memory Usage"]


def test_pairs_are_not_made_across_different_units():
    raw = _storage(["HPE-A"], extra=False).rename(
        columns={"GTI_HPE-A_Capacity_TB": "GTI_HPE-A_Capacity_GB"})
    groups = monitoring.group_series(data_loader.clean_and_aggregate(raw))
    assert len(groups) == 1 and groups[0].pair is None


# ------------------------------ layout ------------------------------------ #
@pytest.mark.parametrize("stream", list(STREAMS))
def test_no_device_metric_filters_and_no_detection_blocks(env, stream):
    at = _open(stream)
    assert not at.sidebar.multiselect
    labels = [e.label for e in at.main.expander]
    assert not any("Detected structure" in l or "Dataset summary" in l for l in labels)
    assert not at.dataframe and not at.metric and not at.success
    assert _charts(at)


def test_storage_shows_every_entity_four_per_row(env):
    at = _open("compute_storage")
    assert _titles(at) == ["GTI Hitachi-A", "GTI HPE-A", "GTI HPE-B", "GTI NetApp",
                           "GTI Pure1", "Other metrics"]       # case-insensitive order
    grid = next(b for b in _walk(at.main) if "-mon_grid" in (getattr(b.proto, "id", "") or ""))
    columns = [c for c in _walk(grid) if type(c).__name__ == "Column"]
    filled = [c for c in columns if c.get("plotly_chart")]
    assert len(columns) == 8 and len(filled) == 6        # 2 rows of 4; 2 empty slots
    assert {c.weight for c in columns} == {0.25}


def _walk(node):
    for child in getattr(node, "children", {}).values():
        yield child
        yield from _walk(child)


def test_network_one_chart_per_device(env):
    at = _open("network")
    assert _titles(at) == [f"SW-{i}" for i in range(1, 7)]


def test_empty_stream_shows_a_short_message(env, tmp_path, monkeypatch):
    monkeypatch.setenv("NUCLEUS_DB_PATH", str(tmp_path / "empty.db"))
    at = _open("facility")
    assert any("No data for this stream yet" in i.value for i in at.info)


# ------------------------------ time range -------------------------------- #
def test_range_defaults_to_the_first_and_last_date_in_the_database(env):
    at = _open("compute_vm")
    rng = at.sidebar.date_input(key="mcvm_range")
    assert rng.value == (dt.date(2026, 1, 1), dt.date(2026, 3, 1))
    assert rng.proto.max == "2026/03/01" and rng.proto.min == "2026/01/01"


def test_changing_the_range_updates_the_charts(env):
    at = _open("network")
    _no_forecast(at, "mnet")
    at.sidebar.date_input(key="mnet_range").set_value(
        (dt.date(2026, 2, 1), dt.date(2026, 2, 10))).run()
    xs = _charts(at)[0]["data"][0]["x"]
    assert xs[0].startswith("2026-02-01") and xs[-1].startswith("2026-02-10")
    assert "1 February 2026 – 10 February 2026" in " ".join(c.value for c in at.caption)


def test_range_follows_newly_saved_data(env):
    at = _open("compute_vm")
    later = pd.date_range("2026-03-02", periods=10, freq="D")
    rows = [[d.strftime("%Y-%m-%d"), "VM-1", "eth0", "vCPU_Usage", 50.0, "%"] for d in later]
    env.upsert("compute_vm", pd.DataFrame(rows, columns=["Timestamp", "Device_Name",
                                                         "Interface", "Metric_Name",
                                                         "Value", "Unit"]))
    at.run()
    assert at.sidebar.date_input(key="mcvm_range").value[1] == dt.date(2026, 3, 11)


# ------------------------------ forecast ---------------------------------- #
def test_forecast_settings_match_analytics(env):
    at = _open("compute_storage")
    for key in ("mcst_method", "mcst_horizon_unit", "mcst_seasonality"):
        assert at.sidebar.selectbox(key=key)
    assert at.sidebar.number_input(key="mcst_horizon_amount").value == 30
    assert at.sidebar.select_slider(key="mcst_cp_scale").value == 0.05
    assert at.sidebar.select_slider(key="mcst_cp_range").value == 0.8


def test_pair_chart_has_forecast_capacity_line_and_full_date(env):
    at = _open("compute_storage")
    at.sidebar.number_input(key="mcst_horizon_amount").set_value(60).run()
    chart = _charts(at)[1]                                  # GTI HPE-A
    traces = [(t["name"], t["line"].get("dash")) for t in chart["data"]]
    assert ("Usage", None) in traces and ("Usage", "dash") in traces
    assert ("Capacity", None) in traces and ("Capacity", "dot") in traces
    # Usage 877 TB growing 3 TB/day, capacity 1000 TB -> full ~41 days later.
    sub = _subtitle(chart)
    assert sub.startswith("latest 1 March 2026 · 100% on ")
    assert sub.endswith("11-April-2026") or sub.endswith("10-April-2026") \
        or sub.endswith("12-April-2026")
    assert chart["layout"]["shapes"]                       # the vertical marker
    assert chart["layout"]["yaxis"]["title"]["text"] == "Value (TB)"


def test_short_horizon_says_below_capacity(env):
    at = _open("compute_storage")
    at.sidebar.number_input(key="mcst_horizon_amount").set_value(5).run()
    assert "below capacity through the horizon" in _subtitle(_charts(at)[0])


def test_forecast_can_be_turned_off(env):
    at = _open("compute_storage")
    _no_forecast(at, "mcst")
    chart = _charts(at)[0]
    assert all(t["line"].get("dash") is None for t in chart["data"])
    assert "100%" not in _subtitle(chart)
    assert not [s for s in at.sidebar.selectbox if s.key == "mcst_method"]


def test_settings_change_the_forecast(env):
    at = _open("network")
    before = _values(_charts(at)[0]["data"][1]["y"])
    at.sidebar.select_slider(key="mnet_cp_scale").set_value(0.5).run()
    at.sidebar.selectbox(key="mnet_seasonality").select("Additive").run()
    after = _values(_charts(at)[0]["data"][1]["y"])
    assert before != after


# ------------------------------ units ------------------------------------- #
def test_explicit_unit_is_used_on_the_axis(env):
    at = _open("facility")
    assert _charts(at)[0]["layout"]["yaxis"]["title"]["text"] == "Value (°C)"


def test_metric_units_override_relabels_without_changing_values(env):
    at = _open("compute_vm")
    _no_forecast(at, "mcvm")
    at.sidebar.selectbox(key="mcvm_unit_vCPU_Usage").select("GB").run()
    chart = _charts(at)[0]
    assert chart["layout"]["yaxis"]["title"]["text"] == "Value (GB)"
    assert _values(chart["data"][0]["y"])[0] == pytest.approx(40.0)


# ------------------------------ state ------------------------------------- #
def test_language_switch_keeps_module_stream_range_and_settings(env):
    at = _open("compute_storage")
    at.sidebar.date_input(key="mcst_range").set_value(
        (dt.date(2026, 1, 15), dt.date(2026, 2, 15))).run()
    at.sidebar.select_slider(key="mcst_cp_range").set_value(0.9).run()
    at.selectbox(key="lang_select").select("ID").run()
    assert not at.exception, at.exception
    assert at.session_state["mode"] == "monitoring"
    assert at.session_state["_active_stream"] == "compute_storage"
    assert at.sidebar.date_input(key="mcst_range").value == (dt.date(2026, 1, 15),
                                                             dt.date(2026, 2, 15))
    assert at.sidebar.select_slider(key="mcst_cp_range").value == 0.9
    assert _titles(at)[-1] == "Metrik lainnya"
    assert any("Pengaturan Pemantauan" in h.value for h in at.sidebar.header)


def test_settings_are_separate_per_stream_and_from_analytics(env):
    at = _open("network")
    at.sidebar.number_input(key="mnet_horizon_amount").set_value(7).run()
    at.session_state["stream_select"] = translations.t("stream.facility", "EN")
    at.run()
    assert at.sidebar.number_input(key="mfac_horizon_amount").value == 30
    at.session_state["stream_select"] = translations.t("stream.network", "EN")
    at.run()
    assert "net_horizon_amount" not in at.session_state       # Analytics untouched


def test_refresh_restores_the_stream_from_the_url(env):
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "viewer"
    at.query_params["mode"] = "monitoring"
    at.query_params["stream"] = "compute_vm"
    at.run()
    assert not at.exception, at.exception
    assert _titles(at) == ["VM-1", "VM-2"]


# ------------------------------ range shortcuts ---------------------------- #
LO, HI = dt.date(2026, 1, 1), dt.date(2026, 3, 1)


@pytest.mark.parametrize("preset, start", [
    ("1w", dt.date(2026, 2, 23)),           # 7 calendar days ending on HI
    ("1m", dt.date(2026, 2, 2)),
    ("3m", LO),                             # would be 2 Dec 2025: clipped to data
    ("6m", LO), ("1y", LO),
])
def test_preset_range_ends_on_the_last_data_date(preset, start):
    import app
    assert app.preset_range(preset, LO, HI) == (start, HI)


def test_long_history_presets():
    import app
    lo, hi = dt.date(2022, 8, 30), dt.date(2026, 11, 20)
    assert app.preset_range("3m", lo, hi) == (dt.date(2026, 8, 21), hi)
    assert app.preset_range("6m", lo, hi) == (dt.date(2026, 5, 21), hi)
    assert app.preset_range("1y", lo, hi) == (dt.date(2025, 11, 21), hi)


def _choice(at, p):
    return at.sidebar.selectbox(key=f"{p}_range_choice")


def test_selector_looks_like_time_granularity(env):
    at = _open("network")
    sel = _choice(at, "mnet")
    gran = at.sidebar.selectbox(key="mnet_granularity")
    assert sel.label == "Time range" and gran.label == "Time granularity"
    assert sel.help and gran.help                      # both show the (?) icon
    assert sel.options == ["All data", "Weekly", "Monthly", "3 Month", "6 Month",
                           "1 Year", "Custom"]
    assert sel.value == "all"
    assert not [b for b in at.sidebar.button if "preset" in (b.key or "")]
    assert not [m for m in at.sidebar.markdown if "**Time range**" in m.value]


def test_shortcut_updates_picker_and_charts(env):
    at = _open("network")
    _no_forecast(at, "mnet")
    _choice(at, "mnet").select("1w").run()
    assert not at.exception, at.exception
    assert at.sidebar.date_input(key="mnet_range").value == (dt.date(2026, 2, 23), HI)
    xs = _charts(at)[0]["data"][0]["x"]
    assert xs[0].startswith("2026-02-23") and xs[-1].startswith("2026-03-01")
    _choice(at, "mnet").select("all").run()
    assert at.sidebar.date_input(key="mnet_range").value == (LO, HI)


def test_editing_dates_switches_to_custom_and_is_kept(env):
    at = _open("network")
    _no_forecast(at, "mnet")
    _choice(at, "mnet").select("1w").run()
    custom = (dt.date(2026, 1, 10), dt.date(2026, 1, 20))
    at.sidebar.date_input(key="mnet_range").set_value(custom).run()
    assert _choice(at, "mnet").value == "custom"
    at.run()                                            # any later rerun
    assert at.sidebar.date_input(key="mnet_range").value == custom
    xs = _charts(at)[0]["data"][0]["x"]
    assert xs[0].startswith("2026-01-10") and xs[-1].startswith("2026-01-20")
    _choice(at, "mnet").select("custom").run()          # re-picking Custom keeps dates
    assert at.sidebar.date_input(key="mnet_range").value == custom
    _choice(at, "mnet").select("1m").run()              # a new shortcut still works
    assert at.sidebar.date_input(key="mnet_range").value == (dt.date(2026, 2, 2), HI)


def test_range_choice_is_per_stream_and_survives_language_and_stream_switch(env):
    at = _open("compute_vm")
    _choice(at, "mcvm").select("1w").run()
    at.selectbox(key="lang_select").select("ID").run()
    assert not at.exception, at.exception
    sel = _choice(at, "mcvm")
    assert sel.value == "1w" and sel.label == "Rentang waktu"
    assert sel.options[:2] == ["Semua data", "Mingguan"]
    assert at.sidebar.date_input(key="mcvm_range").value == (dt.date(2026, 2, 23), HI)
    assert at.session_state["_active_stream"] == "compute_vm"
    at.session_state["stream_select"] = translations.t("stream.facility", "EN")
    at.run()
    assert _choice(at, "mfac").value == "all"
    assert at.sidebar.date_input(key="mfac_range").value == (LO, HI)
    at.session_state["stream_select"] = translations.t("stream.compute", "EN")
    at.run()
    assert _choice(at, "mcvm").value == "1w"
    assert at.sidebar.date_input(key="mcvm_range").value == (dt.date(2026, 2, 23), HI)


def test_no_session_state_warning_for_the_range_widgets(env):
    at = _open("network")
    _choice(at, "mnet").select("3m").run()
    at.sidebar.date_input(key="mnet_range").set_value(
        (dt.date(2026, 1, 5), dt.date(2026, 1, 9))).run()
    texts = " ".join(w.value for w in list(at.sidebar.warning) + list(at.warning))
    assert "Session State API" not in texts


# ------------------------------ stale / missing data ----------------------- #
def _stale_storage():
    """ODC arrays: Hitachi-A/B and NetApp Usage stop on 10 Feb, their Capacity
    keeps reporting; Pure1 stops completely on 5 Feb; HPE-A is up to date."""
    frame = _storage(["HPE-A", "Hitachi-A", "Hitachi-B", "NetApp", "Pure1"], extra=False)
    frame.columns = [c.replace("GTI_", "ODC_") for c in frame.columns]
    dates = pd.to_datetime(frame["Date"])
    for name in ("Hitachi-A", "Hitachi-B", "NetApp"):
        frame.loc[dates > "2026-02-10", f"ODC_{name}_Usage_TB"] = np.nan
    for col in ("ODC_Pure1_Usage_TB", "ODC_Pure1_Capacity_TB"):
        frame.loc[dates > "2026-02-05", col] = np.nan
    return frame


@pytest.fixture()
def stale(env):
    env.drop("compute_storage")
    env.upsert("compute_storage", _stale_storage())
    return env


def _notes(chart):
    return [a["text"] for a in chart["layout"].get("annotations", [])]


def test_stale_devices_keep_their_pair_cards_in_any_range(stale):
    at = _open("compute_storage")
    _no_forecast(at, "mcst")
    full_titles = _titles(at)
    assert full_titles == ["ODC Hitachi-A", "ODC Hitachi-B", "ODC HPE-A",
                           "ODC NetApp", "ODC Pure1"]
    _choice(at, "mcst").select("1w").run()
    assert _titles(at) == full_titles                  # same cards, same order
    assert "Other metrics" not in _titles(at)


def test_note_names_the_missing_line_and_its_last_date(stale):
    at = _open("compute_storage")
    _no_forecast(at, "mcst")
    _choice(at, "mcst").select("1w").run()
    chart = dict(zip(_titles(at), _charts(at)))["ODC Hitachi-A"]
    assert [t["name"] for t in chart["data"]] == ["Capacity"]      # usage missing
    (note,) = _notes(chart)
    assert note.replace("<br>", " ") == ("Usage: no data available for the selected "
                                         "time range (last available data: 10-Feb-2026).")
    assert _subtitle(chart) == "latest 1 March 2026"               # group's last date


def test_card_with_no_data_at_all_says_so_in_the_middle(stale):
    at = _open("compute_storage")
    _no_forecast(at, "mcst")
    _choice(at, "mcst").select("1w").run()
    chart = dict(zip(_titles(at), _charts(at)))["ODC Pure1"]
    assert chart["data"] == []
    (note,) = _notes(chart)
    assert note.replace("<br>", " ") == ("No data available for the selected time range "
                                         "(last available data: 05-Feb-2026).")
    xr = chart["layout"]["xaxis"]["range"]
    assert xr[0].startswith("2026-02-23") and xr[1].startswith("2026-03-02")
    assert _subtitle(chart) == "latest 5 February 2026"


def test_up_to_date_card_has_no_note(stale):
    at = _open("compute_storage")
    _choice(at, "mcst").select("1w").run()
    chart = dict(zip(_titles(at), _charts(at)))["ODC HPE-A"]
    assert not _notes(chart)
    assert ("Usage", "dash") in [(t["name"], t["line"].get("dash")) for t in chart["data"]]


def test_notes_follow_the_language(stale):
    at = _open("compute_storage")
    _no_forecast(at, "mcst")
    _choice(at, "mcst").select("1w").run()
    at.selectbox(key="lang_select").select("ID").run()
    assert not at.exception, at.exception
    charts = dict(zip(_titles(at), _charts(at)))
    assert _notes(charts["ODC NetApp"])[0].replace("<br>", " ") == (
        "Usage: data tidak tersedia untuk rentang waktu yang dipilih "
        "(data terakhir: 10-Feb-2026).")
    assert "data terakhir: 05-Feb-2026" in _notes(charts["ODC Pure1"])[0].replace("<br>", " ")
    assert at.session_state["_active_stream"] == "compute_storage"
    assert _choice(at, "mcst").value == "1w"


def test_range_with_no_data_for_any_device_keeps_every_card(stale, env):
    at = _open("network")
    env.upsert("network", _long(["SW-OLD"], ifaces=("eth0",)).assign(
        Timestamp=lambda d: (pd.to_datetime(d["Timestamp"]) - pd.Timedelta(days=400))
        .dt.strftime("%Y-%m-%d")))
    at.run()
    _no_forecast(at, "mnet")
    at.sidebar.date_input(key="mnet_range").set_value(
        (dt.date(2025, 6, 1), dt.date(2025, 6, 30))).run()      # a gap in the data
    titles = _titles(at)
    assert len(titles) == 7 and "SW-OLD" in titles
    assert all(_notes(c) for c in _charts(at))
    assert not [i for i in at.info if "No data in the selected" in i.value]


@pytest.mark.parametrize("lang, text", [("EN", "05-Aug-2026"), ("ID", "05-Agu-2026")])
def test_short_date_format(lang, text):
    import insight_report
    assert insight_report.format_short_date("2026-08-05", lang) == text
