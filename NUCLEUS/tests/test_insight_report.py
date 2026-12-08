import numpy as np
import pandas as pd
import pytest

import forecasting as fc
import insight_report as ir


def _series(values, unit="%", start="2026-01-01"):
    s = pd.Series(values, index=pd.date_range(start, periods=len(values), freq="D"))
    s.attrs["unit"] = unit
    return s


def _facts(device, metric, values, unit="%", method="Linear Regression",
           horizon=30):
    res = fc.forecast(_series(values, unit), horizon, method, freq="D")
    return ir.facts_from_forecast(device, "—", metric, unit, res)


def _ramp(start, end, n=90, noise=0.0, seed=0):
    rng = np.random.default_rng(seed)
    return np.linspace(start, end, n) + rng.normal(0, noise, n)


# ----------------------------- MAPE in the engine --------------------------- #
def test_mape_is_percentage_error():
    assert fc.mape(np.array([100.0, 200.0]), np.array([110.0, 180.0])) == pytest.approx(10.0)


def test_mape_ignores_zero_actuals_and_handles_all_zero():
    assert fc.mape(np.array([0.0, 100.0]), np.array([5.0, 90.0])) == pytest.approx(10.0)
    assert np.isnan(fc.mape(np.array([0.0, 0.0]), np.array([1.0, 2.0])))


def test_auto_ranks_models_by_mape_and_exposes_it():
    res = fc.forecast(_series(_ramp(40, 60, noise=1.0)), 14, fc.AUTO_METHOD, freq="D")
    scores = res.meta["auto_scores"]
    best = res.meta["auto_choice"]
    assert res.meta["error_metric"] == "MAPE"
    assert scores[best] == min(scores.values())
    assert res.meta["backtest_mape"] == pytest.approx(scores[best])
    assert "RMSE" not in res.notes                    # no stale RMSE wording
    assert all(0 <= v < 100 for v in scores.values())  # percentages, not RMSE scale


def test_manual_method_also_reports_its_backtest_mape():
    res = fc.forecast(_series(_ramp(40, 60, noise=1.0)), 14, "Linear Regression", freq="D")
    assert res.meta["error_metric"] == "MAPE"
    assert res.meta["model_used"] == "Linear Regression"
    assert res.meta["backtest_mape"] is not None and res.meta["backtest_mape"] >= 0


# ------------------------------ formatting ---------------------------------- #
def test_number_and_date_formatting_per_language():
    assert ir.format_int(36073, "EN") == "36,073"
    assert ir.format_int(36073, "ID") == "36.073"
    assert ir.format_pct(3.4249, "EN") == "3.42%"
    assert ir.format_pct(3.4249, "ID") == "3,42%"
    assert ir.format_pct(8.04, "EN", 1, signed=True) == "+8.0%"
    assert ir.format_date("2026-02-09", "EN") == "9 February 2026"
    assert ir.format_date("2026-08-17", "ID") == "17 Agustus 2026"


def test_join_names():
    assert ir.join_names(["a"]) == "a"
    assert ir.join_names(["a", "b"]) == "a and b"
    assert ir.join_names(["a", "b", "c"]) == "a, b, and c"
    assert ir.join_names(["a", "b", "c"], "ID") == "a, b, dan c"
    assert ir.join_names(list("abcdefghij"), "EN", limit=3) == "a, b, c, and 7 more"


# ------------------------------ the narrative -------------------------------- #
def _flat(v, n=90):
    return np.full(n, float(v))


def _text(facts, lang="EN", days=30, stream=""):
    return ir.build_executive_insight(facts, lang, horizon_days=days, stream=stream)


def test_day_date_format_per_language():
    assert ir.format_day_date("2027-07-12", "EN") == "Monday, 12-July-2027"
    assert ir.format_day_date("2027-07-12", "ID") == "Senin, 12-Juli-2027"
    assert ir.format_day_date("2026-03-01", "ID") == "Minggu, 1-Maret-2026"


@pytest.mark.parametrize("metric, available, partner", [
    ("GTI_HPE-A_Usage", ["GTI_HPE-A_Capacity", "GTI_HPE-B_Capacity"], "GTI_HPE-A_Capacity"),
    ("Used_GB", ["Total_GB"], "Total_GB"),
    ("pool1 used", ["POOL1 SIZE"], "POOL1 SIZE"),
    ("GTI_HPE-A_Usage", ["GTI_HPE-B_Capacity"], None),
    ("avg_cpu_max", ["avg_cpu_capacity"], None),          # not a usage metric
    ("Reused_Blocks", ["Recapacity_Blocks"], None),       # whole words only
])
def test_capacity_partner_lookup(metric, available, partner):
    assert ir.capacity_metric_for(metric, available) == partner


def test_two_blocks_in_both_languages():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60, noise=1.0, seed=1))
    en = _text([f], "EN").markdown
    idn = _text([f], "ID").markdown
    assert en.startswith("**Model & Trend Analysis.**")
    assert "\n\n**Projection & Recommendation.**" in en
    assert idn.startswith("**Analisis Model & Tren.**")
    assert "\n\n**Proyeksi & Rekomendasi.**" in idn
    for text in (en, idn):
        assert "MAPE" in text and "Linear Regression" in text and "avg_cpu_max" in text
    assert "30 days" in en and "30 hari" in idn


def test_block_one_counts_series_devices_metrics_and_reliability():
    cpu = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60, noise=1.0, seed=1))
    mem = _facts("SRV-2", "avg_memory_max", _ramp(50, 66, noise=1.0, seed=2))
    text = _text([cpu, mem], "EN", days=45).markdown
    assert "NUCLEUS analyzed 2 series (2 devices, 2 metrics) over the next 45 days" in text
    assert "avg_cpu_max and avg_memory_max" in text
    assert "highly reliable" in text or "reliable" in text
    assert "2 rising" in text and "0 flat" not in text


@pytest.mark.parametrize("mape, en, idn", [
    (5, "highly reliable", "sangat andal"), (15, "reliable", "andal"),
    (30, "fairly reliable", "cukup andal"), (70, "low reliability", "keandalannya rendah"),
])
def test_mape_interpretation(mape, en, idn):
    f = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60))
    f.mape = float(mape)
    assert en in _text([f], "EN").markdown
    assert idn in _text([f], "ID").markdown


def test_percent_metric_gets_a_100_percent_date():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(60, 95), horizon=30)
    out = _text([f], "EN")
    expected = ir.format_day_date(f.full_date, "EN")
    assert f.full_date is not None and f"reaches 100% utilization on **{expected}**" in out.markdown
    assert "over capacity" in out.markdown                   # end value > 100%
    assert out.severity == "critical"
    assert "before " + expected in out.markdown
    idn = _text([f], "ID").markdown
    assert f"mencapai utilisasi 100% pada **{ir.format_day_date(f.full_date, 'ID')}**" in idn


def test_usage_against_its_capacity_in_the_detected_unit():
    res = fc.forecast(_series(_ramp(500, 1000), "TB"), 90, "Linear Regression", freq="D")
    f = ir.facts_from_forecast("All_Devices", "—", "GTI_HPE-A_Usage", "TB", res,
                               capacity=1120, capacity_metric="GTI_HPE-A_Capacity")
    text = _text([f], "EN", days=90, stream="compute_storage").markdown
    assert "measured against 1,120 TB (GTI_HPE-A_Capacity)" in text
    assert "reaches 100% utilization on" in text
    assert " TB" in text and "GB" not in text                  # the data's own unit
    assert "expand storage" in text                            # storage action
    assert f.current_util == pytest.approx(1000 / 1120 * 100)


def test_end_of_horizon_value_date_and_change():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60), horizon=30)
    text = _text([f], "EN").markdown
    end = ir.format_day_date(f.end_date, "EN")
    chg = ir.format_pct(f.change_pct, "EN", 1, signed=True)
    assert f"By {end} it is projected at" in text and f"({chg} versus the current" in text
    assert chg.startswith("+")


def test_rising_but_not_full_within_horizon_says_so():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(30, 40), horizon=30)
    out = _text([f], "EN")
    assert f.full_date is None
    assert "does not reach 100% within the horizon; it is still rising" in out.markdown
    assert "longer horizon" in out.markdown and out.severity == "stable"
    assert "reaches 100% utilization on" not in out.markdown


def test_flat_or_declining_trend_has_no_100_percent_claim():
    down = _facts("SRV-1", "avg_cpu_max", _ramp(60, 40), horizon=30)
    flat = _facts("SRV-1", "avg_cpu_max", _flat(55), horizon=30)
    t_down = _text([down], "ID").markdown
    t_flat = _text([flat], "EN").markdown
    assert "tidak mengarah ke 100% — trennya menurun" in t_down
    assert down.change_pct < 0 and "Trennya turun (-" in t_down
    assert "not heading for 100% — the trend is flat" in t_flat
    assert "The trend is flat (+0.0% over the horizon)" in t_flat
    for t in (t_down, t_flat):
        assert "pada **" not in t and "on **" not in t        # no 100% date


def test_already_full_now():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(90, 101), horizon=10)
    text = _text([f], "EN").markdown
    assert "is already at" in text and "effectively full now" in text
    assert "now — there is no headroom left" in text


def test_unknown_capacity_is_stated_not_invented():
    f = _facts("All_Devices", "GTI_HPE-A_Usage", _ramp(500, 600), unit="", horizon=30)
    text = _text([f], "EN").markdown
    assert "A 100% date cannot be estimated" in text and "unit unspecified" in text
    assert "Metric units" in text
    assert "%" not in text.split("projected at")[1].split("(")[0]   # no fake %
    gb = _facts("SAN", "Used_GB_Total", _ramp(500, 600), unit="GB", horizon=30)
    assert "(unit GB)" in _text([gb], "EN").markdown


def test_large_growth_without_capacity_is_flagged():
    f = _facts("SW-1", "Bandwidth", _ramp(100, 400), unit="Mbps", horizon=30)
    out = _text([f], "EN", stream="network")
    assert out.severity == "elevated"
    assert "check the projected" in out.markdown and "Mbps" in out.markdown


def test_focus_is_the_series_that_fills_up_first():
    slow = _facts("SRV-1", "avg_cpu_max", _ramp(40, 50), horizon=30)
    fast = _facts("SRV-1", "avg_memory_max", _ramp(60, 97), horizon=30)
    also = _facts("SRV-2", "avg_memory_max", _ramp(60, 92), horizon=30)
    text = _text([slow, fast, also], "EN").markdown
    block2 = text.split("**Projection & Recommendation.**")[1]
    assert "SRV-1 · avg_memory_max reaches 100%" in block2
    assert "1 more series also reach 100% within the horizon" in block2
    assert "add memory" in block2


def test_models_that_differ_are_listed_per_series():
    a = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60, noise=1.0, seed=1))
    b = _facts("SRV-1", "avg_memory_max", _ramp(40, 60, noise=1.0, seed=2),
               method="SMA / Exponential Smoothing")
    text = _text([a, b], "EN").markdown
    assert "Best models per series:" in text
    assert "**Linear Regression** — avg_cpu_max" in text


def test_missing_mape_is_stated_instead_of_invented():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60))
    f.mape = None
    assert "could not be measured" in _text([f], "EN").markdown
    assert "belum dapat diukur" in _text([f], "ID").markdown


def test_indonesian_numbers_use_indonesian_separators():
    res = fc.forecast(_series(_ramp(500, 1000), "GB"), 30, "Linear Regression", freq="D")
    f = ir.facts_from_forecast("All_Devices", "—", "Pool_Usage", "GB", res,
                               capacity=1500, capacity_metric="Pool_Capacity")
    text = _text([f], "ID").markdown
    assert "1.500 GB (Pool_Capacity)" in text and "1.000 GB" in text


def test_horizon_label_positional_argument_still_works():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60))
    out = ir.build_executive_insight([f], "ID", "30 Hari")
    assert "30 hari ke depan" in out.markdown                 # derived from forecast


def test_plain_text_for_speech_has_no_markdown():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(40, 60))
    assert "**" not in _text([f], "EN").plain


def test_empty_input_is_rejected():
    with pytest.raises(ValueError):
        ir.build_executive_insight([], "EN")


def test_crossing_85_without_reaching_100_is_explained():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(70, 84), horizon=30)
    out = _text([f], "EN")
    assert f.full_date is None and f.crit_date is not None
    assert out.severity == "critical"
    assert "It passes the 85% critical threshold on " + ir.format_day_date(f.crit_date, "EN") in out.markdown
    assert "Ambang kritis 85% terlampaui pada" in _text([f], "ID").markdown


def test_watch_recommendation_reads_naturally():
    # A neutral name: the stream decides the action (storage).
    f = _facts("SAN-1", "Pool_A_Util", _ramp(60, 72), horizon=30)
    out = _text([f], "EN", stream="compute_storage")
    assert out.severity == "elevated"
    assert ("**Recommendation:** plan to expand storage or tighten retention "
            "and archiving at the next capacity review") in out.markdown
    assert "rencanakan untuk perluas penyimpanan" in _text(
        [f], "ID", stream="compute_storage").markdown


def test_already_above_85_is_stated_without_a_crossing_date():
    f = _facts("SRV-1", "avg_cpu_max", _ramp(80, 88), horizon=10)
    assert f.current_util >= 85 and f.full_date is None
    text = _text([f], "EN").markdown
    assert "already above the 85% critical threshold" in text
    assert "passes the 85%" not in text
    assert "sudah di atas ambang kritis 85%" in _text([f], "ID").markdown


def test_tiny_negative_change_is_not_written_as_minus_zero():
    assert ir.format_pct(-1e-12, "EN", 1, signed=True) == "+0.0%"
    assert ir.format_pct(-0.04, "ID", 1, signed=True) == "+0,0%"
    assert ir.format_pct(-0.06, "EN", 1, signed=True) == "-0.1%"
