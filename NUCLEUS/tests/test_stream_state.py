"""The open stream (and Compute sub-category) survives a language switch and
a refresh, for every stream.

The original bug: the stream selector's label was translated, so switching
language gave Streamlit a new widget, its value was lost and the page fell
back to Network. AppTest cannot render ``st.segmented_control`` across reruns,
so it is replaced by a stub that behaves like a keyed widget whose identity
includes its label: when the label changes, the stored value is dropped.
"""
import json
import os

import pandas as pd
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

import settings_store
import translations

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP = os.path.join(ROOT, "app.py")
LABEL = {s: translations.t(f"stream.{s}", "EN")
         for s in ("compute", "network", "facility")}


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setenv("NUCLEUS_DB_PATH", str(tmp_path / "nucleus_database.db"))
    settings = str(tmp_path / "settings.json")
    with open(settings, "w", encoding="utf-8") as fh:
        json.dump({"data": {"source": "upload"}}, fh)
    monkeypatch.setattr(settings_store.SettingsStore.__init__, "__defaults__",
                        (settings,))
    st.cache_resource.clear()
    seen = {"labels": []}

    def selector(label, options, key=None, **kw):
        seen["labels"].append(label)
        ident = f"_stub_ident_{key}"
        if st.session_state.get(ident) not in (None, label):
            st.session_state.pop(key, None)            # new widget identity
        st.session_state[ident] = label
        return st.session_state.get(key)

    monkeypatch.setattr(st, "segmented_control", selector)
    return seen


def _open(**state):
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    for k, v in state.items():
        at.session_state[k] = v
    at.query_params["mode"] = "analytics"
    at.run()
    assert not at.exception, at.exception
    return at


def _open_stream(at):
    caps = " ".join(c.value for c in at.sidebar.caption)
    for stream, table in (("compute_storage", "compute_storage_data"),
                          ("compute_vm", "compute_vm_data"),
                          ("network", "network_data"),
                          ("facility", "facility_data")):
        if f"the {table} table" in caps or f"tabel {table}" in caps:
            return stream
    return None


def _switch_language(at, code):
    at.selectbox(key="lang_select").select(code).run()
    assert not at.exception, at.exception


@pytest.mark.parametrize("stream, state", [
    ("compute_storage", {"stream_select": LABEL["compute"], "_compute_sub": "storage"}),
    ("compute_vm", {"stream_select": LABEL["compute"], "_compute_sub": "vm"}),
    ("network", {"stream_select": LABEL["network"]}),
    ("facility", {"stream_select": LABEL["facility"]}),
])
def test_language_switch_keeps_the_open_stream(env, stream, state):
    at = _open(**state)
    assert _open_stream(at) == stream
    _switch_language(at, "ID")
    assert _open_stream(at) == stream
    assert at.session_state["_active_stream"] == stream
    assert at.query_params["stream"] == [stream]
    _switch_language(at, "EN")
    assert _open_stream(at) == stream


def test_selector_label_does_not_change_with_language(env):
    at = _open(stream_select=LABEL["facility"])
    _switch_language(at, "ID")
    assert set(env["labels"]) == {"Analytics stream"}


def test_a_lost_widget_value_falls_back_to_the_active_stream(env):
    at = _open(stream_select=LABEL["compute"], _compute_sub="vm")
    at.session_state["stream_select"] = None          # e.g. widget rebuilt
    at.run()
    assert _open_stream(at) == "compute_vm"


@pytest.mark.parametrize("stream", ["compute_storage", "compute_vm", "facility"])
def test_refresh_restores_the_stream_from_the_url(env, stream):
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.query_params["mode"] = "analytics"
    at.query_params["stream"] = stream                # a fresh session
    at.run()
    assert not at.exception, at.exception
    assert _open_stream(at) == stream


def test_unknown_stream_param_lands_on_network(env):
    at = AppTest.from_file(APP, default_timeout=60)
    at.session_state["authenticated"] = True
    at.session_state["username"] = "tester"
    at.session_state["user_role"] = "administrator"
    at.query_params["mode"] = "analytics"
    at.query_params["stream"] = "x'; drop"
    at.run()
    assert _open_stream(at) == "network"


def test_going_home_drops_the_stream_from_the_url(env):
    at = _open(stream_select=LABEL["facility"])
    assert at.query_params["stream"] == ["facility"]
    at.button(key="home_brand_btn").click().run()
    assert "stream" not in at.query_params
