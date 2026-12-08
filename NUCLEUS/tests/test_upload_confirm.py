"""Uploads are only written to SQLite after the user confirms in a dialog.

AppTest cannot drive ``st.file_uploader``, so the uploader is replaced by a
stub returning an in-memory file (``FakeUpload``), the same object on every
rerun, like a real upload that stays in the widget.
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

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app.py")


def _csv(devices=("SRV-A", "SRV-B")):
    rows = []
    for day in pd.date_range("2026-01-01", periods=40, freq="D"):
        for device in devices:
            rows.append([day.strftime("%Y-%m-%d"), device, "eth0", "CPU_Usage",
                         40.0 + day.day % 5, "%"])
    df = pd.DataFrame(rows, columns=["Timestamp", "Device_Name", "Interface",
                                     "Metric_Name", "Value", "Unit"])
    return df.to_csv(index=False).encode()


class FakeUpload(io.BytesIO):
    def __init__(self, data, name="network.csv", file_id="f1"):
        super().__init__(data)
        self.name, self.size, self.file_id = name, len(data), file_id
        self.type = "text/csv"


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
                        lambda label, options, **kw: options[1])
    st.cache_resource.clear()
    holder = {"file": None}
    monkeypatch.setattr(st, "file_uploader", lambda *a, **k: holder["file"])
    return analytics_db.AnalyticsDB(db), holder


def _open():
    at = AppTest.from_file(APP, default_timeout=120)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.query_params["mode"] = "analytics"
    return at


def _btn(at, key):
    return next((b for b in at.button if b.key == key), None)


def _rows(adb):
    return 0 if not adb.has_data("network") else adb.row_count("network")


def test_upload_opens_dialog_and_writes_nothing(env):
    adb, holder = env
    holder["file"] = FakeUpload(_csv())
    at = _open().run()
    assert not at.exception, at.exception
    assert _btn(at, "upload_yes") and _btn(at, "upload_no")
    text = " ".join(m.value for m in at.markdown)
    assert "Do you want to add the data from the file `network.csv`" in text
    assert {m.label: m.value for m in at.metric}["Rows"] == "80"
    assert _rows(adb) == 0
    # The file already feeds the analysis while the dialog is open.
    assert "Waiting for your confirmation" in " ".join(c.value for c in at.caption)


def test_yes_saves_once_and_closes(env):
    adb, holder = env
    holder["file"] = FakeUpload(_csv())
    at = _open().run()
    _btn(at, "upload_yes").click().run()
    assert not at.exception, at.exception
    assert _rows(adb) == 80
    assert at.session_state["_up_state_network"] == "saved"
    at.run()                                                # ordinary rerun
    assert not _btn(at, "upload_yes")                      # dialog stays closed
    assert any("network_data" in s.value for s in at.success)
    at.run()
    assert not _btn(at, "upload_yes") and _rows(adb) == 80


def test_no_keeps_db_untouched_and_does_not_ask_again(env):
    adb, holder = env
    adb.upsert("network", pd.read_csv(io.BytesIO(_csv(devices=("OLD",)))))
    holder["file"] = FakeUpload(_csv())
    at = _open().run()
    _btn(at, "upload_no").click().run()
    assert not at.exception, at.exception
    assert _rows(adb) == 40                                 # only the old rows
    assert at.session_state["_up_state_network"] == "declined"
    # AppTest keeps the dialog's elements from the run that called st.rerun()
    # inside the dialog; the next run shows the real page (checked in Chrome).
    at.run()
    assert not _btn(at, "upload_yes")
    caps = " ".join(c.value for c in at.caption)
    assert "network.csv was not saved to the database" in caps
    # The session still analyzes the declined file, not the database.
    device = next(w for w in at.sidebar.multiselect if w.label == "Device")
    assert set(device.options) == {"SRV-A", "SRV-B"}


def test_dialog_is_dismissible_with_a_decline_callback(env, monkeypatch):
    """Closing with X / Esc must count as "No" (Streamlit calls on_dismiss).

    AppTest cannot press Esc, so this checks the wiring; the real close is
    verified in Chrome.
    """
    _, holder = env
    seen = {}
    real = st.dialog

    def spy(title, **kw):
        seen.update(kw, title=title)
        return real(title, **kw)

    monkeypatch.setattr(st, "dialog", spy)
    holder["file"] = FakeUpload(_csv())
    _open().run()
    assert seen["title"] == "Save to Database?"
    assert callable(seen["on_dismiss"])
    assert seen.get("dismissible", True) is True


def test_a_new_file_asks_again(env):
    adb, holder = env
    holder["file"] = FakeUpload(_csv())
    at = _open().run()
    _btn(at, "upload_no").click().run()
    holder["file"] = FakeUpload(_csv(), name="network2.csv", file_id="f2")
    at.run()
    assert _btn(at, "upload_yes")
    assert "`network2.csv`" in " ".join(m.value for m in at.markdown)


def test_removing_the_file_clears_its_state(env):
    _, holder = env
    holder["file"] = FakeUpload(_csv())
    at = _open().run()
    holder["file"] = None
    at.run()
    assert "_up_state_network" not in at.session_state
    assert not _btn(at, "upload_yes")


def test_unreadable_file_shows_error_without_dialog(env):
    adb, holder = env
    holder["file"] = FakeUpload(b"\x00\x01garbage", name="bad.xlsx")
    at = _open().run()
    assert not _btn(at, "upload_yes")
    assert any("Could not process the file" in e.value for e in at.error)
    assert _rows(adb) == 0


def test_signature_uses_name_size_and_file_id():
    import app
    up = FakeUpload(b"abc", name="a.csv", file_id="x9")
    assert app._upload_signature(up) == ("a.csv", 3, "x9")


def test_dialog_warns_when_saving_would_replace_the_table(env):
    adb, holder = env
    adb.upsert("network", pd.DataFrame({          # different dataset layout
        "ds": ["2026-01-01", "2026-01-02"], "sys_name": ["h1", "h1"],
        "avg_cpu_max": [1.0, 2.0]}))
    holder["file"] = FakeUpload(_csv())
    at = _open().run()
    warn = " ".join(w.value for w in at.warning)
    assert "REPLACES all 2 existing rows in network_data" in warn
    assert _rows(adb) == 2                           # still nothing written


def test_no_replace_warning_when_the_file_merges(env):
    adb, holder = env
    adb.upsert("network", pd.read_csv(io.BytesIO(_csv(devices=("OLD",)))))
    holder["file"] = FakeUpload(_csv())
    at = _open().run()
    assert not any("REPLACES" in w.value for w in at.warning)


def test_rows_replaced_by_matches_upsert(tmp_path):
    adb = analytics_db.AnalyticsDB(str(tmp_path / "x.db"))
    new = pd.read_csv(io.BytesIO(_csv()))
    assert adb.rows_replaced_by("network", new) == 0            # no table yet
    adb.upsert("network", pd.DataFrame({"ds": ["2026-01-01"], "sys_name": ["h"],
                                        "v": [1.0]}))
    assert adb.rows_replaced_by("network", new) == 1
    assert adb.upsert("network", new).mode == "replaced"
    assert adb.rows_replaced_by("network", new) == 0            # now compatible
    assert adb.upsert("network", new).mode != "replaced"
