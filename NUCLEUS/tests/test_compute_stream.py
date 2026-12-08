"""Compute Stream: Storage / VM sub-categories with the full forecasting
dashboard, each on its own table and its own session state.

AppTest cannot drive ``st.segmented_control`` (stream selector) or
``st.file_uploader``, so both are stubbed. The selector stub behaves like the
real widget: it returns the value stored under its key (``stream_select``),
which tests and the submenu callbacks set. The uploader returns
``ui["files"][key]``.
"""
import io
import json
import os

import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import analytics_db
import settings_store
import translations

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app.py")
LABEL = {s: translations.t(f"stream.{s}", "EN")
         for s in ("compute", "network", "facility")}


def _compute_rows(hosts=("APP-01", "APP-02"), days=40):
    rows = []
    for day in pd.date_range("2026-01-01", periods=days, freq="D"):
        for i, host in enumerate(hosts):
            rows.append({"ds": day.strftime("%Y-%m-%d"), "host": host,
                         "avg_cpu_max": 30.0 + i * 5 + day.day % 6,
                         "avg_memory_max": 50.0 + i * 3 + day.day % 4})
    return pd.DataFrame(rows)


def _storage_rows(arrays=("SAN-01", "SAN-02"), days=40):
    rows = []
    for day in pd.date_range("2026-01-01", periods=days, freq="D"):
        for i, arr in enumerate(arrays):
            rows.append({"ds": day.strftime("%Y-%m-%d"), "hostname": arr,
                         "used_capacity_pct": 60.0 + i * 4 + day.day % 5})
    return pd.DataFrame(rows)


def _network_rows():
    rows = []
    for day in pd.date_range("2026-01-01", periods=40, freq="D"):
        for device in ("SRV-A", "SRV-B"):
            rows.append([day.strftime("%Y-%m-%d"), device, "eth0", "CPU_Usage",
                         50.0 + day.day % 7, "%"])
    return pd.DataFrame(rows, columns=["Timestamp", "Device_Name", "Interface",
                                       "Metric_Name", "Value", "Unit"])


class FakeUpload(io.BytesIO):
    def __init__(self, frame, name="compute.csv", file_id="c1"):
        data = frame.to_csv(index=False).encode()
        super().__init__(data)
        self.name, self.size, self.file_id = name, len(data), file_id


@pytest.fixture()
def ui(tmp_path, monkeypatch):
    db = str(tmp_path / "nucleus_database.db")
    monkeypatch.setenv("NUCLEUS_DB_PATH", db)
    settings = str(tmp_path / "settings.json")
    with open(settings, "w", encoding="utf-8") as fh:
        json.dump({"forecasting": {"default_model": "Linear Regression"},
                   "data": {"source": "sample"}}, fh)
    monkeypatch.setattr(settings_store.SettingsStore.__init__, "__defaults__",
                        (settings,))
    st.cache_resource.clear()
    state = {"files": {}, "adb": analytics_db.AnalyticsDB(db)}

    def selector(label, options, key=None, default=None, **kw):
        # Like the real widget: the app seeds the value via Session State, so
        # it must never also pass a default (Streamlit warns about both).
        assert default is None
        return st.session_state.get(key)

    monkeypatch.setattr(st, "segmented_control", selector)
    monkeypatch.setattr(st, "file_uploader",
                        lambda *a, key=None, **k: state["files"].get(key))
    return state


def _open(stream="compute", sub=None):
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


def _switch(at, stream):
    at.session_state["stream_select"] = LABEL[stream]
    at.run()
    assert not at.exception, at.exception


def _ms(at, key):
    return at.sidebar.multiselect(key=key)


def _pick(at, key, values):
    _ms(at, key).set_value(values).run()
    assert not at.exception, at.exception


def _rows(adb, stream):
    return adb.row_count(stream) if adb.has_data(stream) else 0


def _btn(at, key):
    return next((b for b in at.button if b.key == key), None)


def _crumb(at):
    return " ".join(m.value for m in at.markdown
                    if m.value.startswith('<div class="nuc-crumb">'))


# ------------------------------ submenu ----------------------------------- #
def test_submenu_offers_storage_and_vm(ui):
    at = _open()
    assert _btn(at, "compute_sub_storage").label == "Storage"
    assert _btn(at, "compute_sub_vm").label == "VM"
    css = " ".join(m.value for m in at.markdown)
    # Shown on hover of the Compute tab or of the menu, with a hover bridge.
    assert ".st-key-stream_nav:has(" in css and "button:nth-child(1):hover" in css
    assert ".st-key-compute_submenu:hover" in css
    assert ".st-key-compute_submenu::before" in css and "z-index: 1000" in css
    assert "backdrop-filter: blur(24px)" in css


def test_compute_tab_opens_storage_by_default(ui):
    at = _open()
    assert "Storage" in _crumb(at)
    assert _btn(at, "compute_sub_storage").proto.type == "primary"
    assert "compute_storage_data" in " ".join(c.value for c in at.sidebar.caption)


def test_clicking_vm_selects_compute_vm(ui):
    ui["adb"].upsert("compute_vm", _compute_rows())
    at = _open(stream="network")
    _btn(at, "compute_sub_vm").click().run()
    assert not at.exception, at.exception
    assert at.session_state["stream_select"] == LABEL["compute"]
    assert at.session_state["_compute_sub"] == "vm"
    assert "VM" in _crumb(at)
    assert set(_ms(at, "cvm_device").options) == {"APP-01", "APP-02"}


def test_compute_tab_reopens_the_last_sub_category(ui):
    at = _open()
    _btn(at, "compute_sub_vm").click().run()
    _switch(at, "network")
    assert not _crumb(at)
    _switch(at, "compute")                          # plain click on the tab
    assert "VM" in _crumb(at)


# ------------------------------ full dashboard ---------------------------- #
@pytest.mark.parametrize("sub, prefix, table", [
    ("storage", "cst", "compute_storage_data"),
    ("vm", "cvm", "compute_vm_data"),
])
def test_each_sub_category_runs_the_full_forecast(ui, sub, prefix, table):
    ui["adb"].upsert(f"compute_{sub}", _compute_rows())
    at = _open(sub=sub)
    caps = " | ".join(c.value for c in at.caption)
    assert table in caps and "ready for automated forecasting" in caps
    for key in (f"{prefix}_granularity", f"{prefix}_horizon_unit",
                f"{prefix}_method"):
        assert at.sidebar.selectbox(key=key)
    _pick(at, f"{prefix}_device", ["APP-01"])
    _pick(at, f"{prefix}_metric", ["avg_cpu_max"])
    assert at.metric and at.get("plotly_chart")
    assert any("NUCLEUS" in h.value for h in at.subheader)
    from openpyxl import load_workbook
    wb = at.session_state[f"_flt_{prefix}_xlsx_cache"][1]
    summary = {r[0].value: r[1].value for r in
               load_workbook(io.BytesIO(wb))["Summary & Metadata"].iter_rows()
               if r[0].value}
    assert summary["Stream"] == f"Compute - {'Storage' if sub == 'storage' else 'VM'}"


def test_compute_never_shows_the_network_demo_data(ui):
    at = _open()
    assert not at.sidebar.multiselect
    assert any("no data to analyze" in i.value for i in at.info)


# ------------------------------ table isolation --------------------------- #
def test_upload_goes_to_the_active_sub_category_only(ui):
    adb = ui["adb"]
    adb.upsert("network", _network_rows())
    adb.upsert("compute_vm", _compute_rows())
    ui["files"]["cst_upload"] = FakeUpload(_storage_rows())
    at = _open(sub="storage")
    assert {m.label: m.value for m in at.metric}["Target table"] == \
        "compute_storage_data"
    at.button(key="upload_yes").click().run()
    assert _rows(adb, "compute_storage") == 80
    assert _rows(adb, "compute_vm") == 80                   # untouched
    assert list(adb.load("compute_vm").columns) == list(_compute_rows().columns)
    assert _rows(adb, "network") == 80
    assert not adb.has_data("compute") and not adb.has_data("facility")


def test_vm_upload_dialog_names_the_vm_table(ui):
    ui["files"]["cvm_upload"] = FakeUpload(_compute_rows(), file_id="v1")
    at = _open(sub="vm")
    assert {m.label: m.value for m in at.metric}["Target table"] == "compute_vm_data"
    at.button(key="upload_yes").click().run()
    assert _rows(ui["adb"], "compute_vm") == 80
    assert not ui["adb"].has_data("compute_storage")


# ------------------------------ state isolation --------------------------- #
def test_storage_vm_and_network_keep_separate_filters(ui):
    adb = ui["adb"]
    adb.upsert("compute_storage", _storage_rows())
    adb.upsert("compute_vm", _compute_rows())
    adb.upsert("network", _network_rows())
    at = _open(sub="storage")
    assert set(_ms(at, "cst_device").options) == {"SAN-01", "SAN-02"}
    _pick(at, "cst_device", ["SAN-01"])
    _btn(at, "compute_sub_vm").click().run()
    assert set(_ms(at, "cvm_device").options) == {"APP-01", "APP-02"}
    assert _ms(at, "cvm_device").value == []
    _pick(at, "cvm_device", ["APP-02"])
    _switch(at, "network")
    assert _ms(at, "net_device").value == []
    _btn(at, "compute_sub_storage").click().run()
    assert _ms(at, "cst_device").value == ["SAN-01"]
    assert at.session_state["_flt_cvm_device"] == ["APP-02"]


def test_pending_upload_stays_with_its_sub_category(ui):
    ui["files"]["cst_upload"] = FakeUpload(_storage_rows())
    at = _open(sub="storage")
    assert at.session_state["_up_state_compute_storage"] == "pending"
    _btn(at, "compute_sub_vm").click().run()
    at.run()
    assert not _btn(at, "upload_yes")
    assert "_up_state_compute_vm" not in at.session_state


def test_declined_file_is_analyzed_in_session_only(ui):
    ui["files"]["cvm_upload"] = FakeUpload(_compute_rows())
    at = _open(sub="vm")
    at.button(key="upload_no").click().run()
    at.run()
    assert _rows(ui["adb"], "compute_vm") == 0
    assert set(_ms(at, "cvm_device").options) == {"APP-01", "APP-02"}


def test_export_file_name_is_a_clean_slug():
    import excel_export
    from datetime import datetime
    assert excel_export.file_name("Compute - Storage", datetime(2026, 1, 2, 3, 4)) \
        == "nucleus_forecast_compute_storage_20260102_0304.xlsx"
