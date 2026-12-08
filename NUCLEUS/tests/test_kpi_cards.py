"""Highlight cards (Current / Peak Predicted / Projected Change): plain numbers,
and TB above 10,000 shown as PB in Compute - Storage only."""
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


@pytest.fixture(scope="module")
def app_module():
    import app
    return app


@pytest.mark.parametrize("value, unit, stream, signed, text", [
    (19380, "TB", "compute_storage", False, "19.38 PB"),
    (21610, "TB", "compute_storage", False, "21.61 PB"),
    (2220, "TB", "compute_storage", True, "+2220 TB"),        # change below the line
    (22200, "TB", "compute_storage", True, "+22.2 PB"),
    (-15000, "TB", "compute_storage", True, "-15 PB"),
    (10000, "TB", "compute_storage", False, "10000 TB"),       # "> 10,000" only
    (10000.5, "TB", "compute_storage", False, "10 PB"),           # 10.0005 -> 2 dp
    (19380, "TB", "compute_vm", False, "19380 TB"),            # other streams keep TB
    (19380, "TB", "network", False, "19380 TB"),
    (19380, "GB", "compute_storage", False, "19380 GB"),       # only TB converts
    (55000, "", "compute_storage", False, "55000"),
    (52.6712, "%", "compute_storage", False, "52.67%"),
    (955.364, "TB", "compute_storage", False, "955.36 TB"),
    (-0.09817, "%", "network", True, "-0.0982%"),
    (0.0, "TB", "compute_storage", True, "+0 TB"),
    (123456789.0, "MB", "network", False, "123456789 MB"),
])
def test_kpi_value(app_module, value, unit, stream, signed, text):
    assert app_module._kpi_value(value, unit, stream, signed) == text


@pytest.mark.parametrize("value", [1e4, 19380.0, 3.2e7, 1e12, -4.5e9, 1e-7])
def test_never_scientific_notation(app_module, value):
    for unit in ("TB", "GB", "%", ""):
        for stream in ("compute_storage", "network"):
            for signed in (False, True):
                out = app_module._kpi_value(value, unit, stream, signed)
                assert "e+" not in out and "e-" not in out, out


# ------------------------------ in the app -------------------------------- #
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
    frame = pd.DataFrame({"ds": days,
                          "Pool_Used_TB": np.linspace(17000, 19380, 120)})
    adb = analytics_db.AnalyticsDB(db)
    adb.upsert("compute_storage", frame)
    adb.upsert("compute_vm", frame)
    return adb


def _open(sub):
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.session_state["stream_select"] = translations.t("stream.compute", "EN")
    at.session_state["_compute_sub"] = sub
    at.query_params["mode"] = "analytics"
    at.run()
    prefix = {"storage": "cst", "vm": "cvm"}[sub]
    at.sidebar.multiselect(key=f"{prefix}_device").set_value(["All_Devices"]).run()
    at.sidebar.multiselect(key=f"{prefix}_metric").set_value(["Pool_Used_TB"]).run()
    assert not at.exception, at.exception
    return at


def _cards(at):
    return {m.label: m.value for m in at.metric}


def test_storage_cards_show_pb_and_everything_else_stays_tb(env):
    at = _open("storage")
    cards = _cards(at)
    assert cards["Current (All_Devices)"] == "19.38 PB"
    assert cards["Peak Predicted (max of selection)"].endswith(" PB")
    change = cards["Projected Change (primary)"]
    assert change.startswith("+") and change.endswith(" TB")      # < 10,000 TB
    assert all("e+" not in v for v in cards.values())
    # Below the cards nothing changes: chart axis, summary and series stay TB.
    assert '"Value (TB)"' in at.get("plotly_chart")[0].proto.spec
    summary = next(d.value for d in at.dataframe if "Points" in d.value.columns)
    assert summary["Unit"].tolist() == ["TB"] and summary["Max"].iloc[0] == 19380.0
    per_series = next(d.value for d in at.dataframe if "Peak (forecast)" in d.value.columns)
    assert per_series["Unit"].tolist() == ["TB"]
    assert per_series["Peak (forecast)"].iloc[0] > 10_000          # raw TB value


def test_vm_cards_keep_tb_without_scientific_notation(env):
    cards = _cards(_open("vm"))
    assert cards["Current (All_Devices)"] == "19380 TB"
    assert all("e+" not in v and "PB" not in v for v in cards.values())


def test_cards_are_in_a_keyed_container_with_one_line_values(env):
    at = _open("storage")
    css = " ".join(m.value for m in at.markdown)
    assert ".st-key-kpi_cards [data-testid=\"stMetricValue\"]" in css
    assert "white-space: nowrap" in css
