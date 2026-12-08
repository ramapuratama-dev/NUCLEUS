"""Every valid metric column is detected: no cap, sparse metrics included,
and numeric columns are never taken for label columns."""
import numpy as np
import pandas as pd
import pytest

import data_loader as dl

DAYS = pd.date_range("2022-08-30", "2026-11-20", freq="D")


def _storage_file(n_arrays=22, late_from=10, start_share=0.55):
    """Wide file like the Compute Storage upload: Capacity + Usage per array.
    Arrays from ``late_from`` on only report from part-way through the file."""
    n = len(DAYS)
    data = {"Date": DAYS}
    for i in range(n_arrays):
        cap = np.full(n, 1120.0)
        use = 500 + np.arange(n) * 0.1
        if i >= late_from:
            start = int(n * start_share)
            cap[:start] = np.nan
            use[:start] = np.nan
        data[f"GTI_Array{i:03d}_Capacity"] = cap
        data[f"GTI_Array{i:03d}_Usage"] = use
    return pd.DataFrame(data)


def test_the_reported_case_detects_all_44_metrics():
    df = _storage_file()
    det = dl.detect_structure(df)
    assert det.layout == "wide" and len(det.metrics) == 44


def test_hundreds_of_metrics_are_all_detected_and_cleaned():
    df = _storage_file(n_arrays=150, late_from=40)
    det = dl.detect_structure(df)
    assert len(det.metrics) == 300
    cleaned = dl.clean_and_aggregate(df, freq="W")
    assert cleaned["Metric_Name"].nunique() == 300
    assert len(dl.profile_dataframe(cleaned, lang="EN")) == 300
    assert len(dl.metrics_for(cleaned, ["All_Devices"], [])) == 300


def test_a_late_metric_is_not_back_filled_before_it_started():
    df = _storage_file(n_arrays=12, late_from=10)
    cleaned = dl.clean_and_aggregate(df)
    late = cleaned[cleaned["Metric_Name"] == "GTI_Array011_Usage"]
    first = df["GTI_Array011_Usage"].first_valid_index()
    assert late["Timestamp"].min() == df.loc[first, "Date"]


@pytest.mark.parametrize("share", [0.05, 0.3, 0.9])
def test_mostly_blank_metrics_still_count(share):
    df = _storage_file(n_arrays=3, late_from=0, start_share=1 - share)
    assert len(dl.detect_structure(df).metrics) == 6


def test_text_and_empty_columns_are_not_metrics():
    df = _storage_file(n_arrays=2, late_from=9)
    df["Notes"] = ["ok"] * len(df)
    df["Empty"] = np.nan
    assert sorted(dl.detect_structure(df).metrics) == sorted(
        c for c in df.columns if c.startswith("GTI_"))


def test_numeric_share_ignores_blank_cells():
    s = pd.Series([np.nan] * 8 + [1.0, 2.0])
    assert dl.numeric_share(s) == 1.0
    assert dl.numeric_share(pd.Series(["", " ", "5", "x"])) == 0.5
    assert dl.numeric_share(pd.Series([np.nan, np.nan])) == 0.0


@pytest.mark.parametrize("name", ["GTI_Server-A_Usage", "GTI_Node1_Capacity",
                                  "Port_Capacity", "GTI_Host_Usage"])
def test_numeric_column_named_like_a_label_stays_a_metric(name):
    df = _storage_file(n_arrays=2, late_from=9)
    df[name] = 42.0
    det = dl.detect_structure(df)
    assert det.device_column is None and det.interface_column is None
    assert name in det.metrics and len(det.metrics) == 5


def test_wide_file_is_not_mistaken_for_long_layout():
    # "..._Sensor_..." contains a metric-name alias, "..._Usage" a value alias.
    df = _storage_file(n_arrays=2, late_from=9)
    df["GTI_Sensor_Usage"] = 7.0
    det = dl.detect_structure(df)
    assert det.layout == "wide" and "GTI_Sensor_Usage" in det.metrics


def test_real_text_label_columns_are_still_found_by_substring():
    df = pd.DataFrame({"ds": ["2026-01-01", "2026-01-02"],
                       "Device Hostname": ["h1", "h2"], "cpu": [1, 2]})
    assert dl.detect_structure(df).device_column == "Device Hostname"


# ------------------------------ in the app -------------------------------- #
import json
import os

import streamlit as st
from streamlit.testing.v1 import AppTest

import analytics_db
import settings_store
import translations

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "app.py")
LABEL = {s: translations.t(f"stream.{s}", "EN")
         for s in ("compute", "network", "facility")}


def _network_rows():
    rows = []
    for day in pd.date_range("2026-01-01", periods=40, freq="D"):
        for iface in ("eth0", "eth1"):
            rows.append([day.strftime("%Y-%m-%d"), "SRV-A", iface, "CPU_Usage",
                         50.0 + day.day % 7, "%"])
    return pd.DataFrame(rows, columns=["Timestamp", "Device_Name", "Interface",
                                       "Metric_Name", "Value", "Unit"])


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
    frame = _storage_file(n_arrays=22, late_from=10)
    frame["Date"] = frame["Date"].dt.strftime("%Y-%m-%d")
    for stream in ("compute_storage", "compute_vm"):
        adb.upsert(stream, frame)
    adb.upsert("network", _network_rows())
    adb.upsert("facility", _network_rows())
    return adb


def _open(stream, sub=None):
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.session_state["stream_select"] = LABEL[stream]
    if sub:
        at.session_state["_compute_sub"] = sub
    at.query_params["mode"] = "analytics"
    at.run()
    assert not at.exception, at.exception
    return at


def _sidebar_labels(at):
    return [w.label for w in at.sidebar.multiselect]


@pytest.mark.parametrize("sub, prefix", [("storage", "cst"), ("vm", "cvm")])
def test_compute_lists_all_44_metrics_and_has_no_interface(app_env, sub, prefix):
    at = _open("compute", sub)
    assert _sidebar_labels(at) == ["Device", "Metric"]
    assert len(at.sidebar.multiselect(key=f"{prefix}_metric").options) == 44
    md = " ".join(m.value for m in at.markdown)
    assert "Metrics to be analyzed** (44)" in md
    assert "**Interfaces**" not in md
    summary = next(d.value for d in at.dataframe if "Points" in d.value.columns)
    assert len(summary) == 44


def test_compute_forecasts_without_an_interface_choice(app_env):
    at = _open("compute", "storage")
    at.sidebar.multiselect(key="cst_device").set_value(["All_Devices"]).run()
    metrics = at.sidebar.multiselect(key="cst_metric").options
    at.sidebar.multiselect(key="cst_metric").set_value(metrics[:3]).run()
    assert not at.exception, at.exception
    assert at.metric and at.get("plotly_chart")
    assert not any("interface-level data" in i.value for i in at.info)


@pytest.mark.parametrize("stream, prefix", [("network", "net"), ("facility", "fac")])
def test_network_and_facility_keep_the_interface_filter(app_env, stream, prefix):
    at = _open(stream)
    assert _sidebar_labels(at) == ["Device", "Interface", "Metric"]
    at.sidebar.multiselect(key=f"{prefix}_device").set_value(["SRV-A"]).run()
    at.sidebar.multiselect(key=f"{prefix}_metric").set_value(["CPU_Usage"]).run()
    assert any("interface-level data" in i.value for i in at.info)   # still asked
    assert set(at.sidebar.multiselect(key=f"{prefix}_interface").options) == {"eth0", "eth1"}
