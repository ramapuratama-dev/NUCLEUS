"""insight_report.py — the NUCLEUS Insight narrative (capacity decisions).

Two short paragraphs, in English ("EN") or Indonesian ("ID"):

1. Model & Trend Analysis / Analisis Model & Tren: how many series, devices
   and metrics over how many days, which metrics, the recommended algorithm
   with its backtest MAPE and what that MAPE means for reliability, and the
   trend direction.
2. Projection & Recommendation / Proyeksi & Rekomendasi: when the focus
   series reaches 100% utilization (``Monday, 12-July-2027`` /
   ``Senin, 12-Juli-2027``), its value and date at the end of the horizon with
   the change versus now, and one practical next step.

Utilization is only computed when it is defined: the metric is in percent, or
a capacity in the same unit is supplied (e.g. the matching ``..._Capacity``
metric). Otherwise the narrative says no capacity is known instead of inventing
one. The 100% date comes from the selected model's forecast; nothing is
extrapolated beyond the horizon. Units are the ones detected from the data.

The module has no Streamlit dependency, so it is unit-testable in isolation.
Numbers are formatted per language (ID uses "." for thousands and "," for
decimals).
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd

# Utilization bands (percent) used for the capacity assessment.
WARN_PCT = 70.0
CRIT_PCT = 85.0
# Relative growth over the horizon that is considered material for metrics
# without an absolute capacity (any unit other than percent).
GROWTH_NOTABLE_PCT = 20.0

_SEVERITY_RANK = {"stable": 0, "elevated": 1, "critical": 2}
_NO_INTERFACE = ("", "—")

_MONTHS = {
    "EN": ["January", "February", "March", "April", "May", "June", "July",
           "August", "September", "October", "November", "December"],
    "ID": ["Januari", "Februari", "Maret", "April", "Mei", "Juni", "Juli",
           "Agustus", "September", "Oktober", "November", "Desember"],
}


# --------------------------------------------------------------------------- #
# Formatting helpers (shared with the UI)
# --------------------------------------------------------------------------- #
def _lang(lang: Optional[str]) -> str:
    return "ID" if (lang or "EN").upper() == "ID" else "EN"


def _swap(text: str, lang: str) -> str:
    """Convert 1,234.56 to the Indonesian 1.234,56 when ``lang`` is ID."""
    if lang == "ID":
        return text.replace(",", "\0").replace(".", ",").replace("\0", ".")
    return text


def format_int(n, lang: str = "EN") -> str:
    """Whole number with thousands separators: 36,073 (EN) / 36.073 (ID)."""
    return _swap(f"{int(n):,}", _lang(lang))


def format_number(v: float, lang: str = "EN", decimals: int = 2) -> str:
    """Compact number: thousands separators from 1,000, else fixed decimals."""
    lang = _lang(lang)
    text = f"{v:,.0f}" if abs(v) >= 1000 else f"{v:.{decimals}f}"
    return _swap(text, lang)


def format_pct(v: float, lang: str = "EN", decimals: int = 2,
               signed: bool = False) -> str:
    """Percentage text such as 3.42% (EN) / 3,42% (ID).

    A value that rounds to zero is written as 0 (never "-0.0%")."""
    if round(v, decimals) == 0:
        v = 0.0
    text = f"{v:+.{decimals}f}" if signed else f"{v:.{decimals}f}"
    return _swap(text, _lang(lang)) + "%"


def format_date(ts, lang: str = "EN") -> str:
    """Long date such as ``9 February 2026`` / ``9 Februari 2026``."""
    ts = pd.Timestamp(ts)
    return f"{ts.day} {_MONTHS[_lang(lang)][ts.month - 1]} {ts.year}"


def join_names(names: list, lang: str = "EN", limit: int = 8) -> str:
    """'a', 'a and b', 'a, b, and c' (ID: 'dan'); long lists are truncated."""
    lang = _lang(lang)
    names = [str(n) for n in names]
    word = "dan" if lang == "ID" else "and"
    more = None
    if len(names) > limit:
        more = len(names) - limit
        names = names[:limit]
    if more:
        tail = f"{more} lainnya" if lang == "ID" else f"{more} more"
        return ", ".join(names) + f", {word} {tail}"
    if len(names) <= 1:
        return "".join(names)
    if len(names) == 2:
        return f"{names[0]} {word} {names[1]}"
    return ", ".join(names[:-1]) + f", {word} {names[-1]}"


# --------------------------------------------------------------------------- #
# Facts extracted from a forecast
# --------------------------------------------------------------------------- #
FULL_PCT = 100.0          # "full" utilization
TREND_FLAT_PCT = 1.0      # |change| below this over the horizon reads as flat

_WEEKDAYS = {
    "EN": ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday",
           "Sunday"],
    "ID": ["Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu"],
}

# Usage-like words and the capacity words they pair with
# ("GTI_HPE-A_Usage" -> "GTI_HPE-A_Capacity").
_USAGE_WORDS = ("usage", "used", "consumed", "utilization", "utilisation",
                "terpakai", "pemakaian")
_CAPACITY_WORDS = ("capacity", "total", "size", "provisioned", "kapasitas")


_SHORT_MONTHS = {
    "EN": ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct",
           "Nov", "Dec"],
    "ID": ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt",
           "Nov", "Des"],
}


def format_short_date(ts, lang: str = "EN") -> str:
    """``05-Nov-2026`` / ``05-Agu-2026`` (DD-MMM-YYYY)."""
    ts = pd.Timestamp(ts)
    return f"{ts.day:02d}-{_SHORT_MONTHS[_lang(lang)][ts.month - 1]}-{ts.year}"


def format_day_date(ts, lang: str = "EN") -> str:
    """``Monday, 12-July-2027`` / ``Senin, 12-Juli-2027``."""
    ts = pd.Timestamp(ts)
    lang = _lang(lang)
    return (f"{_WEEKDAYS[lang][ts.weekday()]}, {ts.day}-"
            f"{_MONTHS[lang][ts.month - 1]}-{ts.year}")


def capacity_metric_for(metric: str, available) -> Optional[str]:
    """The capacity metric that pairs with a usage metric, if present.

    Swaps one usage word for a capacity word, matching whole name parts and
    ignoring case: ``GTI_HPE-A_Usage`` -> ``GTI_HPE-A_Capacity``,
    ``Used_GB`` -> ``Total_GB``. Returns None when the metric is not a usage
    metric or no partner exists in ``available``.
    """
    lookup = {str(a).lower(): str(a) for a in available}
    for word in _USAGE_WORDS:
        pattern = re.compile(rf"(?<![a-z]){word}(?![a-z])", re.IGNORECASE)
        if not pattern.search(metric):
            continue
        for cap in _CAPACITY_WORDS:
            candidate = pattern.sub(cap, metric, count=1).lower()
            if candidate in lookup and lookup[candidate] != metric:
                return lookup[candidate]
    return None


@dataclass
class SeriesFacts:
    device: str
    interface: str
    metric: str
    unit: str
    model: str
    auto: bool
    mape: Optional[float]
    current: float
    end_value: float
    end_date: Optional[pd.Timestamp]
    last_date: Optional[pd.Timestamp]
    peak: float
    # Utilization (%) when it is defined: the metric itself is in %, or a
    # capacity in the same unit is known. None otherwise.
    capacity: Optional[float] = None
    capacity_metric: str = ""
    current_util: Optional[float] = None
    end_util: Optional[float] = None
    peak_util: Optional[float] = None
    full_date: Optional[pd.Timestamp] = None      # first forecast step at 100%
    crit_date: Optional[pd.Timestamp] = None      # first forecast step at CRIT_PCT

    @property
    def has_util(self) -> bool:
        return self.current_util is not None

    @property
    def change_pct(self) -> Optional[float]:
        """End-of-horizon value versus the current value, in percent."""
        if not self.current:
            return None
        return (self.end_value - self.current) / abs(self.current) * 100.0

    @property
    def trend(self) -> str:
        chg = self.change_pct
        if chg is None:
            return "flat" if self.end_value == self.current else (
                "up" if self.end_value > self.current else "down")
        if chg > TREND_FLAT_PCT:
            return "up"
        if chg < -TREND_FLAT_PCT:
            return "down"
        return "flat"

    @property
    def full_name(self) -> str:
        where = self.device
        if self.interface not in _NO_INTERFACE:
            where = f"{self.device} ({self.interface})"
        return f"{where} · {self.metric}"


def facts_from_forecast(device: str, interface: str, metric: str, unit: str,
                        result, capacity: Optional[float] = None,
                        capacity_metric: str = "") -> SeriesFacts:
    """Build ``SeriesFacts`` from a ``forecasting.ForecastResult``.

    ``capacity`` (same unit as the metric) turns the values into utilization;
    for a metric measured in % the values already are utilization.
    """
    fc, hist = result.forecast, result.history
    meta = result.meta or {}
    unit = (unit or "").strip()
    mape = meta.get("backtest_mape")
    mape = float(mape) if mape is not None and np.isfinite(mape) else None

    if unit == "%":
        scale, capacity, capacity_metric = 1.0, None, ""
    elif capacity is not None and np.isfinite(capacity) and capacity > 0:
        scale = 100.0 / float(capacity)
    else:
        scale, capacity, capacity_metric = None, None, ""

    current = float(hist.iloc[-1])
    facts = SeriesFacts(
        device=device, interface=interface or "", metric=metric, unit=unit,
        model=meta.get("model_used") or str(result.method).split("→")[-1].strip(),
        auto="auto_choice" in meta,
        mape=mape,
        current=current,
        end_value=float(fc.iloc[-1]) if len(fc) else current,
        end_date=fc.index[-1] if len(fc) else None,
        last_date=hist.index[-1] if len(hist) else None,
        peak=float(fc.max()) if len(fc) else current,
        capacity=float(capacity) if capacity is not None else None,
        capacity_metric=capacity_metric or "",
    )
    if scale is not None:
        util = fc * scale
        facts.current_util = current * scale
        facts.end_util = float(util.iloc[-1]) if len(util) else facts.current_util
        facts.peak_util = float(util.max()) if len(util) else facts.current_util
        full = util[util >= FULL_PCT]
        facts.full_date = full.index[0] if len(full) else None
        crit = util[util >= CRIT_PCT]
        facts.crit_date = crit.index[0] if len(crit) else None
    return facts


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #
def mape_quality(mape: float) -> str:
    """Accuracy band for a MAPE value (Lewis, 1982)."""
    if mape < 10:
        return "high"
    if mape < 20:
        return "good"
    if mape < 50:
        return "moderate"
    return "limited"


def severity(f: SeriesFacts) -> str:
    """``critical`` / ``elevated`` / ``stable`` for one series (box colour)."""
    if f.has_util:
        if f.current_util >= FULL_PCT or f.full_date is not None \
                or f.peak_util >= CRIT_PCT:
            return "critical"
        return "elevated" if f.peak_util >= WARN_PCT else "stable"
    chg = f.change_pct
    return "elevated" if chg is not None and chg >= GROWTH_NOTABLE_PCT else "stable"


def _risk_key(f: SeriesFacts):
    secondary = f.peak_util if f.has_util else (f.change_pct or 0.0)
    # Among critical series, the one that fills up first comes first.
    soon = -(f.full_date.value if f.full_date is not None else 0)
    return (_SEVERITY_RANK[severity(f)], f.full_date is not None, soon, secondary)


def _category(metric: str, stream: str = "") -> str:
    m = metric.lower()
    if "cpu" in m:
        return "cpu"
    if "mem" in m or "ram" in m:
        return "mem"
    if any(k in m for k in ("bandwidth", "traffic", "throughput", "bps",
                            "link", "interface")):
        return "net"
    if any(k in m for k in ("disk", "storage", "volume", "lun", "pool")):
        return "disk"
    if "temp" in m:
        return "temp"
    if any(k in m for k in ("power", "watt", "kw")):
        return "power"
    # The stream says what the resource is when the name does not.
    return {"compute_storage": "disk", "compute_vm": "cpu",
            "network": "net"}.get(stream, "default")


# --------------------------------------------------------------------------- #
# Wording
# --------------------------------------------------------------------------- #
_T = {
    "EN": {
        "head1": "**Model & Trend Analysis.**",
        "head2": "**Projection & Recommendation.**",
        "device": ("{n} device", "{n} devices"),
        "metric": ("{n} metric", "{n} metrics"),
        "series": ("{n} series", "{n} series"),
        "days": ("{n} day", "{n} days"),
        "intro": "NUCLEUS analyzed {series} ({devices}, {metrics}) over the next {days}: {names}.",
        "model_one": "The recommended model is **{model}** with a MAPE of {mape} — {quality}.",
        "model_nomape": ("The model applied is **{model}**; its MAPE could not be "
                         "measured (too little history or near-zero values), so "
                         "treat the projection as indicative."),
        "model_all": "**{model}** is recommended for every series (MAPE {mape}) — {quality}.",
        "model_mix": "Best models per series: {items}.",
        "model_focus": " For {name}, it is {quality} (MAPE {mape}).",
        "quality": {"high": "highly reliable", "good": "reliable",
                    "moderate": "fairly reliable, read it with some caution",
                    "limited": "low reliability, use it as a rough indication only"},
        "trend_one": {"up": "The trend is rising ({chg} over the horizon).",
                      "down": "The trend is declining ({chg} over the horizon).",
                      "flat": "The trend is flat ({chg} over the horizon)."},
        "trend_multi": "Trend: {counts}; the steepest rise is {top} ({chg}).",
        "trend_multi_norise": "Trend: {counts}; none of the series is rising.",
        "trend_count": {"up": "{n} rising", "flat": "{n} flat", "down": "{n} declining"},
        "full_now": ("{name} is already at {util} utilization — it is effectively full now."),
        "full_in": ("At this rate {name} reaches 100% utilization on **{date}** "
                    "(in about {days})."),
        "full_not_up": ("{name} does not reach 100% within the horizon; it is "
                        "still rising and ends at {util} utilization."),
        "past_crit": " It passes the {crit} critical threshold on {date}.",
        "above_crit": " It is already above the {crit} critical threshold.",
        "full_not_flat": ("{name} is not heading for 100% — the trend is "
                          "{trend} at around {util} utilization."),
        "full_nocap": ("A 100% date cannot be estimated for {name}: no capacity "
                       "is known for it ({unit})."),
        "trend_word": {"flat": "flat", "down": "declining"},
        "settings": "Custom settings applied to every model: {items}.",
        "set_season": "seasonality {mode}",
        "set_scale": "changepoint scale {v}",
        "set_range": "changepoint range {v}",
        "season_mode": {"none": "off", "additive": "additive",
                        "multiplicative": "multiplicative", "auto": "auto"},
        "unit_none": "unit unspecified",
        "unit_is": "unit {unit}",
        "cap_ref": " Utilization is measured against {cap} ({capname}).",
        "end": " By {date} it is projected at {value} ({chg} versus the current {current}).",
        "end_nochg": " By {date} it is projected at {value} (currently {current}).",
        "over": "over capacity",
        "others_full": " {k} more series also reach 100% within the horizon.",
        "rec_now": "**Recommendation:** {action} now — there is no headroom left.",
        "rec_soon": ("**Recommendation:** {action} before {date}, allowing time "
                     "for procurement and change windows."),
        "rec_watch": ("**Recommendation:** plan to {action} at the next capacity "
                      "review and keep alerts at {warn} and {crit}."),
        "rec_longer": ("**Recommendation:** no action is needed yet; re-run the "
                       "forecast with a longer horizon to see when it fills up."),
        "rec_growth": ("**Recommendation:** check the projected {value} against "
                       "provisioned capacity and {action} if headroom is thin."),
        "rec_nocap": ("**Recommendation:** include the matching capacity metric "
                      "or set the unit to % under Metric units so NUCLEUS can "
                      "date the 100% point."),
        "rec_ok": ("**Recommendation:** no action is needed; keep routine "
                   "monitoring and refresh the forecast as new data arrives."),
        "actions": {
            "cpu": "add compute capacity or rebalance workloads across hosts",
            "mem": "right-size or add memory",
            "net": "plan a link upgrade or rebalance traffic",
            "disk": "expand storage or tighten retention and archiving",
            "temp": "review cooling capacity in the affected zone",
            "power": "review power headroom and redundancy",
            "default": "add capacity or move workload off the affected resource",
        },
    },
    "ID": {
        "head1": "**Analisis Model & Tren.**",
        "head2": "**Proyeksi & Rekomendasi.**",
        "device": ("{n} perangkat", "{n} perangkat"),
        "metric": ("{n} metrik", "{n} metrik"),
        "series": ("{n} deret data", "{n} deret data"),
        "days": ("{n} hari", "{n} hari"),
        "intro": "NUCLEUS menganalisis {series} ({devices}, {metrics}) untuk {days} ke depan: {names}.",
        "model_one": "Model yang direkomendasikan adalah **{model}** dengan MAPE {mape} — {quality}.",
        "model_nomape": ("Model yang dipakai adalah **{model}**; MAPE-nya belum "
                         "dapat diukur (riwayat terlalu pendek atau nilai mendekati "
                         "nol), jadi anggap proyeksi ini sebagai gambaran awal."),
        "model_all": "**{model}** direkomendasikan untuk semua deret (MAPE {mape}) — {quality}.",
        "model_mix": "Model terbaik per deret: {items}.",
        "model_focus": " Untuk {name}, hasilnya {quality} (MAPE {mape}).",
        "quality": {"high": "sangat andal", "good": "andal",
                    "moderate": "cukup andal, baca dengan sedikit kehati-hatian",
                    "limited": "keandalannya rendah, pakai hanya sebagai gambaran kasar"},
        "trend_one": {"up": "Trennya naik ({chg} selama horizon).",
                      "down": "Trennya turun ({chg} selama horizon).",
                      "flat": "Trennya datar ({chg} selama horizon)."},
        "trend_multi": "Tren: {counts}; kenaikan tertajam pada {top} ({chg}).",
        "trend_multi_norise": "Tren: {counts}; tidak ada deret yang naik.",
        "trend_count": {"up": "{n} naik", "flat": "{n} datar", "down": "{n} turun"},
        "full_now": ("{name} sudah berada di utilisasi {util} — praktis sudah penuh saat ini."),
        "full_in": ("Dengan laju ini {name} mencapai utilisasi 100% pada **{date}** "
                    "(sekitar {days} lagi)."),
        "full_not_up": ("{name} belum mencapai 100% dalam horizon ini; trennya "
                        "masih naik dan berakhir di utilisasi {util}."),
        "past_crit": " Ambang kritis {crit} terlampaui pada {date}.",
        "above_crit": " Nilainya sudah di atas ambang kritis {crit}.",
        "full_not_flat": ("{name} tidak mengarah ke 100% — trennya {trend} di "
                          "sekitar utilisasi {util}."),
        "full_nocap": ("Tanggal 100% belum bisa diperkirakan untuk {name}: "
                       "kapasitasnya tidak diketahui ({unit})."),
        "trend_word": {"flat": "datar", "down": "menurun"},
        "settings": "Pengaturan khusus diterapkan ke semua model: {items}.",
        "set_season": "musiman {mode}",
        "set_scale": "skala changepoint {v}",
        "set_range": "rentang changepoint {v}",
        "season_mode": {"none": "nonaktif", "additive": "aditif",
                        "multiplicative": "multiplikatif", "auto": "otomatis"},
        "unit_none": "satuan tidak tercantum",
        "unit_is": "satuan {unit}",
        "cap_ref": " Utilisasi dihitung terhadap {cap} ({capname}).",
        "end": " Pada {date} nilainya diproyeksikan {value} ({chg} dibanding nilai saat ini {current}).",
        "end_nochg": " Pada {date} nilainya diproyeksikan {value} (saat ini {current}).",
        "over": "melebihi kapasitas",
        "others_full": " {k} deret lain juga mencapai 100% dalam horizon ini.",
        "rec_now": "**Rekomendasi:** segera {action} — sudah tidak ada ruang tersisa.",
        "rec_soon": ("**Rekomendasi:** {action} sebelum {date}, dengan menyisakan "
                     "waktu untuk pengadaan dan jadwal perubahan."),
        "rec_watch": ("**Rekomendasi:** rencanakan untuk {action} pada tinjauan "
                      "kapasitas berikutnya dan pertahankan peringatan di {warn} "
                      "dan {crit}."),
        "rec_longer": ("**Rekomendasi:** belum perlu tindakan; jalankan ulang "
                       "prakiraan dengan horizon lebih panjang untuk melihat kapan "
                       "kapasitasnya penuh."),
        "rec_growth": ("**Rekomendasi:** cocokkan proyeksi {value} dengan kapasitas "
                       "terpasang dan {action} bila ruangnya menipis."),
        "rec_nocap": ("**Rekomendasi:** sertakan metrik kapasitas pasangannya atau "
                      "atur satuannya ke % di Metric units agar NUCLEUS dapat "
                      "menentukan tanggal 100%."),
        "rec_ok": ("**Rekomendasi:** belum perlu tindakan; lanjutkan pemantauan "
                   "rutin dan perbarui prakiraan saat data baru masuk."),
        "actions": {
            "cpu": "tambah kapasitas komputasi atau seimbangkan ulang beban antar-host",
            "mem": "sesuaikan ukuran atau tambah memori",
            "net": "rencanakan peningkatan tautan atau seimbangkan ulang trafik",
            "disk": "perluas penyimpanan atau perketat retensi dan pengarsipan",
            "temp": "tinjau kapasitas pendinginan di zona terkait",
            "power": "tinjau cadangan daya dan redundansinya",
            "default": "tambah kapasitas atau pindahkan beban dari sumber daya terkait",
        },
    },
}


# --------------------------------------------------------------------------- #
# Report
# --------------------------------------------------------------------------- #
@dataclass
class Insight:
    """The narrative as paragraphs plus its overall severity."""
    paragraphs: list
    severity: str

    @property
    def markdown(self) -> str:
        return "\n\n".join(self.paragraphs)

    @property
    def plain(self) -> str:
        """Text without Markdown emphasis (for text-to-speech)."""
        return self.markdown.replace("**", "")


def _short_names(facts: list) -> dict:
    """Compact, unambiguous labels for comparing the analyzed series."""
    devices = {(f.device, f.interface) for f in facts}
    metrics = {f.metric for f in facts}
    names = {}
    for f in facts:
        if len(devices) == 1:
            names[id(f)] = f.metric
        elif len(metrics) == 1:
            names[id(f)] = f.full_name.rsplit(" · ", 1)[0]
        else:
            names[id(f)] = f.full_name
    return names


def _val(v: float, unit: str, lang: str) -> str:
    text = format_number(v, lang)
    if not unit:
        return text
    return text + (unit if unit.strip() == "%" else f" {unit}")


def _plural(pair: tuple, n: int, lang: str) -> str:
    return pair[0 if n == 1 else 1].format(n=format_int(n, lang))


def _days_between(a, b) -> int:
    return max(int((pd.Timestamp(b) - pd.Timestamp(a)).days), 0)


_PARAM_DEFAULTS = {"seasonality": "auto", "changepoint_scale": 0.05,
                   "changepoint_range": 0.8}


def _settings_sentence(params: Optional[dict], T: dict, lang: str) -> str:
    """'Custom settings: ...' when any setting differs from its default."""
    if not params:
        return ""
    changed = []
    for key, default in _PARAM_DEFAULTS.items():
        value = params.get(key, default)
        if value == default or (isinstance(default, float)
                                and abs(float(value) - default) < 1e-9):
            continue
        if key == "seasonality":
            changed.append(T["set_season"].format(mode=T["season_mode"][value]))
        elif key == "changepoint_scale":
            changed.append(T["set_scale"].format(v=_swap(f"{float(value):g}", lang)))
        else:
            changed.append(T["set_range"].format(v=format_pct(float(value) * 100, lang, 0)))
    return T["settings"].format(items=", ".join(changed)) if changed else ""


def build_executive_insight(facts: list, lang: str = "EN",
                            horizon_label: str = "", *,
                            horizon_days: Optional[int] = None,
                            stream: str = "",
                            params: Optional[dict] = None) -> Insight:
    """Compose the two-paragraph capacity summary for the analyzed series.

    ``facts`` holds one ``SeriesFacts`` per series; the series with the
    highest capacity risk (soonest to fill up) is the focus of the projection
    and the recommendation. ``horizon_days`` is the forecast horizon in days
    (derived from the forecast when omitted); ``stream`` helps pick the
    recommended action when the metric name does not say what it measures.
    ``horizon_label`` is accepted for backward compatibility and unused.
    ``params`` (seasonality / changepoint_scale / changepoint_range) is named
    in the first block when it differs from the defaults.
    """
    if not facts:
        raise ValueError("no_series")
    lang = _lang(lang)
    T = _T[lang]
    focus = max(facts, key=_risk_key)
    short = _short_names(facts)
    multi = len(facts) > 1
    if horizon_days is None:
        horizon_days = (_days_between(focus.last_date, focus.end_date)
                        if focus.last_date is not None and focus.end_date is not None
                        else 0)

    def chg_text(f):
        c = f.change_pct
        return format_pct(c, lang, 1, signed=True) if c is not None else "-"

    # ------------------------------ paragraph 1 ----------------------------- #
    n_dev = len({(f.device, f.interface) for f in facts})
    n_met = len({f.metric for f in facts})
    parts = [T["intro"].format(
        series=_plural(T["series"], len(facts), lang),
        devices=_plural(T["device"], n_dev, lang),
        metrics=_plural(T["metric"], n_met, lang),
        days=_plural(T["days"], int(horizon_days), lang),
        names=join_names(sorted({f.metric for f in facts}), lang))]

    models = {f.model for f in facts}
    scored = [f.mape for f in facts if f.mape is not None]
    if not multi or len(models) == 1 and len(scored) <= 1:
        if focus.mape is None:
            parts.append(T["model_nomape"].format(model=focus.model))
        else:
            parts.append(T["model_one"].format(
                model=focus.model, mape=format_pct(focus.mape, lang),
                quality=T["quality"][mape_quality(focus.mape)]))
    elif len(models) == 1:
        lo, hi = format_pct(min(scored), lang), format_pct(max(scored), lang)
        parts.append(T["model_all"].format(
            model=focus.model, mape=lo if lo == hi else f"{lo}–{hi}",
            # The weakest fit decides how far the whole set can be trusted.
            quality=T["quality"][mape_quality(max(scored))]))
    else:
        by_model: dict = {}
        for f in facts:
            by_model.setdefault(f.model, []).append(f)
        items = "; ".join(
            f"**{model}** — {join_names([short[id(f)] for f in group], lang, limit=3)}"
            for model, group in sorted(by_model.items(),
                                       key=lambda kv: -len(kv[1])))
        parts.append(T["model_mix"].format(items=items))
        if focus.mape is not None:
            parts.append(T["model_focus"].format(
                name=short[id(focus)], mape=format_pct(focus.mape, lang),
                quality=T["quality"][mape_quality(focus.mape)]).strip())

    if multi:
        counts = {k: sum(1 for f in facts if f.trend == k) for k in ("up", "flat", "down")}
        counted = ", ".join(T["trend_count"][k].format(n=format_int(v, lang))
                            for k, v in counts.items() if v)
        rising = [f for f in facts if f.trend == "up" and f.change_pct is not None]
        if rising:
            top = max(rising, key=lambda f: f.change_pct)
            parts.append(T["trend_multi"].format(counts=counted, top=short[id(top)],
                                                 chg=chg_text(top)))
        else:
            parts.append(T["trend_multi_norise"].format(counts=counted))
    else:
        parts.append(T["trend_one"][focus.trend].format(chg=chg_text(focus)))
    settings = _settings_sentence(params, T, lang)
    if settings:
        parts.append(settings)
    p1 = T["head1"] + " " + " ".join(parts)

    # ------------------------------ paragraph 2 ----------------------------- #
    name = focus.full_name if not multi else short[id(focus)]
    unit = focus.unit
    if focus.has_util:
        util_now = format_pct(focus.current_util, lang, 1)
        if focus.current_util >= FULL_PCT:
            full = T["full_now"].format(name=name, util=util_now)
        elif focus.full_date is not None:
            full = T["full_in"].format(
                name=name, date=format_day_date(focus.full_date, lang),
                days=_plural(T["days"], max(_days_between(focus.last_date,
                                                          focus.full_date), 1), lang))
        elif focus.trend == "up":
            full = T["full_not_up"].format(name=name,
                                           util=format_pct(focus.end_util, lang, 1))
            # Explains a red (critical) box that has no 100% date.
            if focus.current_util >= CRIT_PCT:
                full += T["above_crit"].format(crit=format_pct(CRIT_PCT, lang, 0))
            elif focus.crit_date is not None:
                full += T["past_crit"].format(
                    crit=format_pct(CRIT_PCT, lang, 0),
                    date=format_day_date(focus.crit_date, lang))
        else:
            full = T["full_not_flat"].format(name=name,
                                             trend=T["trend_word"][focus.trend],
                                             util=format_pct(focus.end_util, lang, 1))
        if focus.capacity is not None:
            full += T["cap_ref"].format(cap=_val(focus.capacity, unit, lang),
                                        capname=focus.capacity_metric)
    else:
        full = T["full_nocap"].format(
            name=name, unit=T["unit_is"].format(unit=unit) if unit else T["unit_none"])

    end_value = _val(focus.end_value, unit, lang)
    if focus.has_util and focus.end_util > FULL_PCT:
        # A projection past 100% means demand beyond what exists; say so.
        end_value += f" — {T['over']}"
    end_args = dict(
        date=format_day_date(focus.end_date, lang) if focus.end_date is not None else "-",
        value=end_value,
        current=_val(focus.current, unit, lang))
    if focus.change_pct is None:
        end = T["end_nochg"].format(**end_args)
    else:
        end = T["end"].format(chg=chg_text(focus), **end_args)

    others = [f for f in facts if f is not focus and f.has_util
              and (f.full_date is not None or f.current_util >= FULL_PCT)]
    if others:
        end += T["others_full"].format(k=format_int(len(others), lang))

    action = T["actions"][_category(focus.metric, stream)]
    warn, crit = format_pct(WARN_PCT, lang, 0), format_pct(CRIT_PCT, lang, 0)
    if focus.has_util:
        if focus.current_util >= FULL_PCT:
            rec = T["rec_now"].format(action=action)
        elif focus.full_date is not None:
            rec = T["rec_soon"].format(action=action,
                                       date=format_day_date(focus.full_date, lang))
        elif severity(focus) != "stable":
            rec = T["rec_watch"].format(action=action, warn=warn, crit=crit)
        elif focus.trend == "up":
            rec = T["rec_longer"]
        else:
            rec = T["rec_ok"]
    elif severity(focus) == "elevated":
        rec = T["rec_growth"].format(value=_val(focus.end_value, unit, lang),
                                     action=action)
    elif focus.trend == "up":
        rec = T["rec_nocap"]
    else:
        rec = T["rec_ok"]

    p2 = f"{T['head2']} {full}{end} {rec}"
    overall = max((severity(f) for f in facts), key=_SEVERITY_RANK.get)
    return Insight(paragraphs=[p1, p2], severity=overall)
