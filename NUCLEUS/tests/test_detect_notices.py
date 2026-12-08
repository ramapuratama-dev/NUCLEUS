"""Detection banners sit in one keyed container that fades out after 5 s (CSS
only). The key is per stream and per analyzed data, so a new analysis shows
them again while ordinary reruns do not."""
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
        json.dump({"data": {"source": "upload"}}, fh)
    monkeypatch.setattr(settings_store.SettingsStore.__init__, "__defaults__",
                        (settings,))
    monkeypatch.setattr(st, "segmented_control",
                        lambda label, options, key=None, **kw: st.session_state.get(key))
    st.cache_resource.clear()
    days = pd.date_range("2026-01-01", periods=40, freq="D").strftime("%Y-%m-%d")
    adb = analytics_db.AnalyticsDB(db)
    for stream in STREAMS:
        adb.upsert(stream, pd.DataFrame({"ds": days, "Load_Pct": np.linspace(40, 50, 40)}))
    return adb


def _open(stream):
    base, sub, _ = STREAMS[stream]
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.session_state["stream_select"] = translations.t(f"stream.{base}", "EN")
    if sub:
        at.session_state["_compute_sub"] = sub
    at.query_params["mode"] = "analytics"
    at.run()
    assert not at.exception, at.exception
    return at


def _notice_keys(at):
    """(key, block) of every keyed container named detect_notices_*.

    AppTest exposes a container's key as the suffix of ``proto.id``
    (``$$ID-<hash>-<key>``)."""
    found = []

    def walk(node):
        for child in getattr(node, "children", {}).values():
            ident = getattr(getattr(child, "proto", None), "id", "") or ""
            if "-detect_notices_" in ident:
                found.append((ident.split("-", 2)[-1], child))
            walk(child)
    walk(at.main)
    return found


@pytest.mark.parametrize("stream", list(STREAMS))
def test_banners_are_wrapped_and_keyed_per_stream(env, stream):
    at = _open(stream)
    found = _notice_keys(at)
    assert len(found) == 1
    name, block = found[0]
    assert name.startswith(f"detect_notices_{STREAMS[stream][2]}_")
    inner = [e.value for e in block.success] + [e.value for e in block.info]
    assert any("NUCLEUS analysis finalized" in v for v in inner)
    assert any("Successfully detected" in v for v in inner)
    assert any("No device column found" in v for v in inner)
    css = " ".join(m.value for m in block.markdown)
    assert "animation: nucNoticeOut 0.6s ease 5s forwards" in css
    assert "*:has(> [class*=\"st-key-detect_notices_\"])" in css


def test_key_is_stable_across_reruns_and_language(env):
    at = _open("compute_storage")
    first = _notice_keys(at)[0][0]
    at.sidebar.multiselect(key="cst_device").set_value(["All_Devices"]).run()
    assert _notice_keys(at)[0][0] == first
    at.selectbox(key="lang_select").select("ID").run()
    assert not at.exception, at.exception
    assert _notice_keys(at)[0][0] == first
    assert at.session_state["_active_stream"] == "compute_storage"
    assert at.sidebar.multiselect(key="cst_device").value == ["All_Devices"]


def test_new_data_gets_a_new_key(env):
    at = _open("network")
    before = _notice_keys(at)[0][0]
    days = pd.date_range("2026-03-01", periods=20, freq="D").strftime("%Y-%m-%d")
    env.upsert("network", pd.DataFrame({"ds": days, "Load_Pct": np.linspace(50, 60, 20)}))
    at.run()
    assert _notice_keys(at)[0][0] != before


def test_streams_get_different_keys(env):
    keys = {s: _notice_keys(_open(s))[0][0] for s in STREAMS}
    assert len(set(keys.values())) == 4
