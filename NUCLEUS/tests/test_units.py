"""Units come from the data only: unit column / value cells, then the metric
name, otherwise unspecified. Nothing is guessed and values are not converted."""
import pandas as pd
import pytest

import data_loader as dl
import excel_export
import forecasting


def _wide(columns, days=40):
    idx = pd.date_range("2026-01-01", periods=days, freq="D").strftime("%Y-%m-%d")
    data = {"ds": idx}
    for name, value in columns.items():
        data[name] = [value] * days
    return pd.DataFrame(data)


def _units(cleaned):
    return dict(cleaned.groupby("Metric_Name")["Unit"].first())


@pytest.mark.parametrize("name, unit", [
    ("GTI_HPE-A_Capacity", ""), ("GTI_HPE-A_Usage", ""), ("avg_cpu_max", ""),
    ("Used_GB", "GB"), ("Size (TB)", "TB"), ("disk-mb", "MB"), ("KB_free", "KB"),
    ("UsedGB", "GB"), ("CPU_Pct", "%"), ("Load %", "%"), ("Memory Percent", "%"),
    ("Bandwidth_Mbps", ""), ("kbit_rate", ""), ("items_ms", ""),
])
def test_unit_from_name_needs_an_explicit_unit(name, unit):
    assert dl.unit_from_name(name) == unit


@pytest.mark.parametrize("raw, unit", [
    ("GB", "GB"), ("gigabytes", "GB"), (" tb ", "TB"), ("(MB)", "MB"),
    ("kb", "KB"), ("Percent", "%"), ("persen", "%"), ("%", "%"),
    ("", ""), ("nan", ""), (None, ""), ("-", ""), ("Unknown", ""),
    ("Mbps", "Mbps"), ("°C", "°C"),            # other explicit units are kept
])
def test_normalize_unit(raw, unit):
    assert dl.normalize_unit(raw) == unit


def test_screenshot_case_capacity_and_usage_stay_unspecified():
    df = _wide({"GTI_HPE-A_Capacity": 1120, "GTI_HPE-A_Usage": 553.06})
    cleaned = dl.clean_and_aggregate(df)
    assert _units(cleaned) == {"GTI_HPE-A_Capacity": "", "GTI_HPE-A_Usage": ""}
    profile = dl.profile_dataframe(cleaned, lang="EN")
    assert set(profile["Unit"]) == {dl.UNSPECIFIED}
    assert profile["Max"].tolist() == [1120.0, 553.06]          # values untouched


def test_unit_in_the_column_name_is_used():
    cleaned = dl.clean_and_aggregate(_wide({"Capacity_TB": 4.5, "Used (GB)": 900,
                                            "Usage_Pct": 61}))
    assert _units(cleaned) == {"Capacity_TB": "TB", "Used (GB)": "GB",
                               "Usage_Pct": "%"}


def test_unit_column_is_normalized_and_beats_the_name():
    df = pd.DataFrame({
        "Timestamp": ["2026-01-01", "2026-01-02"] * 2,
        "Device_Name": ["SAN"] * 4,
        "Metric_Name": ["Capacity_GB", "Capacity_GB", "Usage", "Usage"],
        "Value": [4, 4, 70, 71],
        "UOM": ["terabytes", "TB", "percent", "%"],
    })
    cleaned = dl.clean_and_aggregate(df)
    assert _units(cleaned) == {"Capacity_GB": "TB", "Usage": "%"}


def test_blank_unit_cells_fall_back_to_the_name():
    df = pd.DataFrame({
        "Timestamp": ["2026-01-01", "2026-01-02"] * 2,
        "Device_Name": ["SAN"] * 4,
        "Metric_Name": ["Free_MB", "Free_MB", "Usage", "Usage"],
        "Value": [1, 2, 3, 4],
        "Satuan": ["", None, "", ""],
    })
    assert _units(dl.clean_and_aggregate(df)) == {"Free_MB": "MB", "Usage": ""}


def test_units_written_in_the_values_are_read_and_numbers_kept():
    df = _wide({"Usage": "85%", "Capacity": "1.2 TB"})
    det = dl.detect_structure(df)
    assert det.ok and set(det.metrics) == {"Usage", "Capacity"}
    cleaned = dl.clean_and_aggregate(df)
    assert _units(cleaned) == {"Usage": "%", "Capacity": "TB"}
    assert set(cleaned["Value"]) == {85.0, 1.2}


def test_mixed_units_are_flagged_not_converted():
    df = pd.DataFrame({
        "Timestamp": ["2026-01-01", "2026-01-02"],
        "Device_Name": ["SAN", "SAN"], "Metric_Name": ["Size", "Size"],
        "Value": [900, 1], "Unit": ["GB", "TB"],
    })
    cleaned = dl.clean_and_aggregate(df)
    assert cleaned["Unit"].iloc[0] == "Mixed (GB, TB)"
    assert sorted(cleaned["Value"]) == [1.0, 900.0]


def test_series_and_export_carry_the_unit_or_the_marker():
    cleaned = dl.clean_and_aggregate(_wide({"Capacity": 1120, "Used_GB": 500}))
    unknown = dl.get_series(cleaned, "All_Devices", "Capacity")
    known = dl.get_series(cleaned, "All_Devices", "Used_GB")
    assert unknown.attrs["unit"] == "" and known.attrs["unit"] == "GB"
    res = forecasting.forecast(unknown, 5, "Linear Regression", freq="D")
    frame = excel_export.timeline_frame([{
        "device": "All_Devices", "interface": "", "metric": "Capacity", "unit": "",
        "result": res}], has_interfaces=False)
    assert set(frame["Unit"]) == {"—"}


def test_explicit_sample_units_are_unchanged():
    cleaned = dl.clean_and_aggregate(dl.sample_dataframe())
    assert set(cleaned["Unit"]) == {"%", "Mbps"}


# ------------------------------ in the app -------------------------------- #
import json
import os

import streamlit as st
from streamlit.testing.v1 import AppTest

import analytics_db
import settings_store

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "app.py")


@pytest.fixture()
def app_env(tmp_path, monkeypatch):
    db = str(tmp_path / "nucleus_database.db")
    monkeypatch.setenv("NUCLEUS_DB_PATH", db)
    settings = str(tmp_path / "settings.json")
    with open(settings, "w", encoding="utf-8") as fh:
        json.dump({"forecasting": {"default_model": "Linear Regression"},
                   "data": {"source": "upload"}}, fh)
    monkeypatch.setattr(settings_store.SettingsStore.__init__, "__defaults__",
                        (settings,))
    monkeypatch.setattr(st, "segmented_control",
                        lambda label, options, key=None, **kw: st.session_state.get(key))
    st.cache_resource.clear()
    adb = analytics_db.AnalyticsDB(db)
    days = pd.date_range("2026-01-01", periods=40, freq="D").strftime("%Y-%m-%d")
    adb.upsert("network", pd.DataFrame({
        "ds": days, "sys_name": ["SAN-1"] * 40,
        "GTI_Capacity": [1120.0] * 40,
        "GTI_Usage": [500.0 + i for i in range(40)],
        "Used_GB": [300.0 + i for i in range(40)]}))
    return adb


def _open_app():
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.query_params["mode"] = "analytics"
    at.run()
    assert not at.exception, at.exception
    return at


def _summary_units(at):
    frame = next(d.value for d in at.dataframe if "Points" in d.value.columns)
    return dict(zip(frame["Metric"], frame["Unit"]))


def _select(at, key, values):
    at.sidebar.multiselect(key=key).set_value(values).run()
    assert not at.exception, at.exception


def test_summary_shows_the_marker_and_the_stated_unit(app_env):
    at = _open_app()
    assert _summary_units(at) == {"GTI_Capacity": "—", "GTI_Usage": "—",
                                  "Used_GB": "GB"}


def test_metric_units_start_on_the_detected_unit(app_env):
    at = _open_app()
    _select(at, "net_device", ["SAN-1"])
    _select(at, "net_metric", ["Used_GB", "GTI_Capacity"])
    pickers = {s.key: s.value for s in at.sidebar.selectbox
               if s.key.startswith("net_unit_")}
    assert pickers == {"net_unit_Used_GB": "GB (detected)",
                       "net_unit_GTI_Capacity": "— (unspecified)"}


def test_overriding_a_detected_unit_relabels_only(app_env):
    at = _open_app()
    _select(at, "net_device", ["SAN-1"])
    _select(at, "net_metric", ["Used_GB"])
    before = {m.label: m.value for m in at.metric}
    assert before["Current (SAN-1)"] == "339 GB"
    at.sidebar.selectbox(key="net_unit_Used_GB").select("TB").run()
    assert not at.exception, at.exception
    after = {m.label: m.value for m in at.metric}
    assert after["Current (SAN-1)"] == "339 TB"                 # same number
    assert _summary_units(at)["Used_GB"] == "TB"
    assert '"Value (TB)"' in at.get("plotly_chart")[0].proto.spec


def test_picked_unit_relabels_without_changing_values(app_env):
    at = _open_app()
    _select(at, "net_device", ["SAN-1"])
    _select(at, "net_metric", ["GTI_Capacity"])
    kpis = {m.label: m.value for m in at.metric}
    assert kpis["Peak Predicted (max of selection)"] == "1120"     # no unit made up
    at.sidebar.selectbox(key="net_unit_GTI_Capacity").select("TB").run()
    assert not at.exception, at.exception
    assert _summary_units(at)["GTI_Capacity"] == "TB"
    kpis = {m.label: m.value for m in at.metric}
    assert kpis["Peak Predicted (max of selection)"] == "1120 TB"
    chart = at.get("plotly_chart")[0].proto.spec
    assert '"Value (TB)"' in chart
