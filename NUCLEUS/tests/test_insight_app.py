"""NUCLEUS Insight in the app: capacity pairing from the stream's own data,
language follows the selector, the stream stays put."""
import json
import os

import numpy as np
import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import analytics_db
import settings_store
import translations

APP = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                   "app.py")


@pytest.fixture()
def env(tmp_path, monkeypatch):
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
    days = pd.date_range("2026-01-01", periods=120, freq="D").strftime("%Y-%m-%d")
    adb = analytics_db.AnalyticsDB(db)
    adb.upsert("compute_storage", pd.DataFrame({
        "ds": days,
        "GTI_A_Capacity_GB": 1000.0,
        "GTI_A_Usage_GB": np.linspace(600, 950, 120),
        "GTI_B_Capacity_TB": 2.0,                       # different unit
        "GTI_B_Usage_GB": np.linspace(600, 950, 120),
    }))
    return adb


def _open():
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.session_state["stream_select"] = translations.t("stream.compute", "EN")
    at.session_state["_compute_sub"] = "storage"
    at.query_params["mode"] = "analytics"
    at.run()
    assert not at.exception, at.exception
    return at


def _insight(at):
    return " ".join(e.value for e in list(at.success) + list(at.warning) + list(at.error)
                    if "Analysis" in e.value or "Analisis" in e.value)


def _choose(at, metric):
    at.sidebar.multiselect(key="cst_device").set_value(["All_Devices"]).run()
    at.sidebar.multiselect(key="cst_metric").set_value([metric]).run()
    at.sidebar.number_input(key="cst_horizon_amount").set_value(60).run()
    assert not at.exception, at.exception


def test_usage_is_measured_against_its_capacity_from_the_data(env):
    at = _open()
    _choose(at, "GTI_A_Usage_GB")                    # Capacity not selected
    text = _insight(at)
    assert "measured against 1,000 GB (GTI_A_Capacity_GB)" in text
    assert "reaches 100% utilization on **" in text
    assert "over the next 60 days" in text
    assert "expand storage" in text


def test_no_pairing_across_different_units(env):
    at = _open()
    _choose(at, "GTI_B_Usage_GB")                    # its capacity is in TB
    text = _insight(at)
    assert "A 100% date cannot be estimated" in text and "(unit GB)" in text


def test_language_switch_changes_the_narrative_not_the_stream(env):
    at = _open()
    _choose(at, "GTI_A_Usage_GB")
    assert "**Model & Trend Analysis.**" in _insight(at)
    at.selectbox(key="lang_select").select("ID").run()
    assert not at.exception, at.exception
    text = _insight(at)
    assert "**Analisis Model & Tren.**" in text and "**Proyeksi & Rekomendasi.**" in text
    assert "1.000 GB (GTI_A_Capacity_GB)" in text and "60 hari ke depan" in text
    assert at.session_state["_active_stream"] == "compute_storage"
    assert at.sidebar.multiselect(key="cst_metric").value == ["GTI_A_Usage_GB"]
