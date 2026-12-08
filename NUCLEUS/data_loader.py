"""data_loader.py — Excel ingestion, flexible detection, cleaning and aggregation
for NUCLEUS.

Pure module: no Streamlit, no other project imports. Everything here is unit
testable in isolation.

The loader is tolerant of real-world spreadsheets:
  * column names are matched case-insensitively and via common aliases
  * the timestamp column is auto-detected when not named explicitly
  * both LONG format (one row per reading with a Metric_Name column) and
    WIDE format (one column per metric) are supported and auto-unpivoted
  * units are optional: read from a unit column, the value cells or the metric
  name when stated there, and left unspecified otherwise (never guessed)
"""
from __future__ import annotations

import io
import re
from dataclasses import dataclass, field
from typing import Optional, Union

import numpy as np
import pandas as pd

REQUIRED_COLUMNS = ["Timestamp", "Device_Name", "Interface", "Metric_Name", "Value", "Unit"]

NO_INTERFACE = "—"  # placeholder when a dataset has no interface dimension

FileLike = Union[str, bytes, "io.BufferedReader", "io.BytesIO"]

# Common aliases for each canonical column (lower-cased, non-alphanumeric stripped).
_ALIASES = {
    "Timestamp": [
        "timestamp", "time", "datetime", "date", "ds", "waktu", "tanggal",
        "collectiontime", "polltime", "recordedat", "capturedat", "ts",
    ],
    "Device_Name": [
        "devicename", "device", "host", "hostname", "server", "node", "nodename",
        "instance", "entity", "resource", "perangkat", "machine", "equipment",
        "deviceid", "sysname",
    ],
    "Interface": [
        "interface", "interfacename", "ifname", "ifdescr", "port", "portname",
        "iface", "antarmuka", "circuit", "link",
    ],
    "Metric_Name": [
        "metricname", "metric", "counter", "kpi", "measurement", "indicator",
        "parameter", "metrik", "sensor", "signal",
    ],
    "Value": [
        "value", "val", "reading", "measure", "amount", "nilai", "y", "data",
        "result", "usage",
    ],
    "Unit": [
        "unit", "units", "uom", "satuan", "measureunit", "unitofmeasure",
    ],
}

# --------------------------------------------------------------------------- #
# Units
# --------------------------------------------------------------------------- #
# A unit is only ever taken from the data itself, in this order:
#   1. a unit column (Unit / Satuan / UOM ...) or a unit written in the value
#      ("85%", "1.2 TB");
#   2. a unit stated in the metric / column name (Used_GB, Size (TB), CPU_Pct);
#   3. otherwise it stays unspecified (""), shown as UNSPECIFIED. Nothing is
#      guessed from words such as "Capacity" or "Usage", and values are never
#      converted between units.
SUPPORTED_UNITS = ("TB", "GB", "MB", "KB", "%")
UNSPECIFIED = "—"

_UNIT_ALIASES = {
    "TB": ("tb", "tbyte", "tbytes", "terabyte", "terabytes"),
    "GB": ("gb", "gbyte", "gbytes", "gigabyte", "gigabytes"),
    "MB": ("mb", "mbyte", "mbytes", "megabyte", "megabytes"),
    "KB": ("kb", "kbyte", "kbytes", "kilobyte", "kilobytes"),
    "%": ("%", "pct", "percent", "percentage", "persen", "prosen"),
}
_ALIAS_TO_UNIT = {a: u for u, aliases in _UNIT_ALIASES.items() for a in aliases}
_BLANK_UNITS = {"", "nan", "none", "null", "na", "n/a", "-", "—", "unknown",
                "unspecified"}
# "85%", "1.2 TB", "-3.5gb": a plain number with an optional supported unit.
_VALUE_WITH_UNIT = re.compile(
    r"^\s*([-+]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][-+]?\d+)?)\s*"
    r"(%|tb|gb|mb|kb|tbyte|gbyte|mbyte|kbyte)?\s*$", re.IGNORECASE)


def normalize_unit(value: object) -> str:
    """Canonical unit for a unit-column / metadata value.

    Supported spellings map to TB / GB / MB / KB / %. Blank-like values give
    "" (unspecified). Any other explicit unit (e.g. "Mbps", "°C") is kept as
    written: it comes from the data, so it is not discarded or re-labelled.
    """
    if value is None:
        return ""
    text = str(value).strip()
    key = text.lower().strip("()[] ")
    if key in _BLANK_UNITS:
        return ""
    return _ALIAS_TO_UNIT.get(key.replace(" ", ""), text)


def unit_from_name(name: object) -> str:
    """Unit stated in a metric / column name, or "" when there is none.

    Matches whole tokens only, so "Used_GB", "Size (TB)", "disk-mb", "CPU_Pct",
    "Load %" and "Memory Percent" are recognised while "Capacity", "Usage",
    "Mbps" or "kbit" are not.
    """
    text = str(name)
    if "%" in text:
        return "%"
    tokens = re.split(r"[^a-z0-9]+", text.lower())
    # Also split camelCase / glued suffixes such as "UsedGB" or "SizeTB".
    tokens += [m.lower() for m in re.findall(r"(?<=[a-z0-9])(TB|GB|MB|KB|Pct)\b",
                                              text)]
    for token in reversed(tokens):        # a trailing unit wins
        if token in _ALIAS_TO_UNIT:
            return _ALIAS_TO_UNIT[token]
    return ""


def parse_numeric(series: pd.Series) -> tuple:
    """(numbers, units) for a value column that may carry units in its cells.

    "85%" -> (85.0, "%"), "1.2 TB" -> (1.2, "TB"), 7 -> (7.0, ""). Cells that
    are not numbers become NaN. The numbers are never rescaled.
    """
    numeric = pd.to_numeric(series, errors="coerce")
    units = pd.Series("", index=series.index, dtype=object)
    if series.dtype != object:
        return numeric, units
    todo = numeric.isna() & series.notna()
    if todo.any():
        found = series[todo].astype(str).str.extract(_VALUE_WITH_UNIT)
        numeric = numeric.copy()
        numeric[todo] = pd.to_numeric(found[0], errors="coerce")
        units[todo] = found[1].fillna("").map(normalize_unit)
    return numeric, units


def consolidate_unit(units) -> str:
    """One label for a series: its single unit, "" if none, or a visible
    "Mixed (GB, TB)" marker when the rows disagree (values are not converted).
    """
    distinct = sorted({u for u in units if u})
    if not distinct:
        return ""
    if len(distinct) == 1:
        return distinct[0]
    return "Mixed (" + ", ".join(distinct) + ")"


def numeric_share(series: pd.Series) -> float:
    """Share of the *non-blank* cells that are numbers (0.0 if all blank).

    Blank cells (NaN, "", spaces) are ignored: a metric that only started
    reporting part-way through the file is still a metric.
    """
    filled = series[series.notna()]
    if filled.dtype == object:
        filled = filled[filled.astype(str).str.strip() != ""]
    if filled.empty:
        return 0.0
    return float(parse_numeric(filled)[0].notna().mean())


def display_unit(unit: object) -> str:
    """Unit as shown to the user: the unit itself, or UNSPECIFIED."""
    return str(unit) if unit not in (None, "") and str(unit).strip() else UNSPECIFIED


def _norm(name: object) -> str:
    """Normalize a column name for matching: lower-case, keep alphanumerics only."""
    return re.sub(r"[^a-z0-9]", "", str(name).strip().lower())


def _infer_unit(metric_name: str) -> str:
    """Unit from a metric name; only an explicitly stated unit counts."""
    return unit_from_name(metric_name)


def parse_timestamps(series: pd.Series) -> pd.Series:
    """Parse a column to datetime, tolerating compact numeric date codes.

    Handles plain datetimes as well as integer/string codes like ``YYYYMMDD``
    (e.g. 20250701) and ``YYYYMMDDHH`` / ``YYYYMMDDHHMM`` that pandas would not
    otherwise recognize without an explicit format.
    """
    # Compact numeric date codes (e.g. 20250701) must be checked FIRST, because
    # pd.to_datetime would otherwise read a bare integer as nanoseconds since the
    # epoch (giving a 1970 timestamp) rather than a YYYYMMDD date.
    text = series.astype(str).str.strip().str.replace(r"\.0$", "", regex=True)
    digits = text.str.fullmatch(r"\d{8,14}")
    if digits.fillna(False).mean() >= 0.6:
        for fmt in ("%Y%m%d", "%Y%m%d%H", "%Y%m%d%H%M", "%Y%m%d%H%M%S"):
            cand = pd.to_datetime(text, format=fmt, errors="coerce")
            if cand.notna().mean() >= 0.6:
                return cand

    # Normal path for real datetimes / parseable strings.
    parsed = pd.to_datetime(series, errors="coerce")
    return parsed


# --------------------------------------------------------------------------- #
# Loading
# --------------------------------------------------------------------------- #
def load_excel(file: FileLike, sheet_name: object = 0) -> pd.DataFrame:
    """Read an Excel file (path, bytes or file-like) into a DataFrame.

    Raises ValueError with a human-readable message on failure.
    """
    try:
        # Raw bytes that are neither an .xlsx (zip, "PK") nor a legacy .xls
        # (OLE2) container are treated as a plain-text CSV upload.
        is_csv = isinstance(file, bytes) and not file.startswith(
            (b"PK", b"\xd0\xcf\x11\xe0"))
        if isinstance(file, bytes):
            file = io.BytesIO(file)
        if is_csv:
            df = pd.read_csv(file)
        else:
            df = pd.read_excel(file, engine="openpyxl", sheet_name=sheet_name)
    except Exception as exc:  # noqa: BLE001 - surface a friendly message
        raise ValueError(f"Could not read the Excel file: {exc}") from exc
    if isinstance(df, dict):  # multiple sheets requested -> take the first
        df = next(iter(df.values()))
    # Drop fully-empty columns/rows that spreadsheets often carry.
    df = df.dropna(axis=1, how="all").dropna(axis=0, how="all")
    if df.empty:
        raise ValueError("The uploaded Excel file contains no rows.")
    df.columns = [str(c).strip() for c in df.columns]
    return df


# --------------------------------------------------------------------------- #
# Flexible column detection
# --------------------------------------------------------------------------- #
_LABEL_COLUMNS = ("Device_Name", "Interface", "Metric_Name", "Unit")


def _match_columns(df: pd.DataFrame) -> dict:
    """Map each canonical column to an actual column name in `df` (or None)."""
    norm_to_actual = {_norm(c): c for c in df.columns}
    mapping: dict[str, Optional[str]] = {}
    for canonical, aliases in _ALIASES.items():
        found = None
        # exact normalized alias match first
        for alias in [canonical] + aliases:
            if _norm(alias) in norm_to_actual:
                found = norm_to_actual[_norm(alias)]
                break
        # then substring containment (e.g. "Device Hostname"). Label columns
        # must hold text, so a numeric metric whose name merely contains an
        # alias ("GTI_Server-A_Usage", "Port_Capacity") is left as a metric.
        if found is None:
            for norm_col, actual in norm_to_actual.items():
                if any(_norm(a) and _norm(a) in norm_col for a in aliases):
                    if canonical in _LABEL_COLUMNS and \
                            numeric_share(df[actual]) >= 0.5:
                        continue
                    found = actual
                    break
        mapping[canonical] = found
    return mapping


def _detect_timestamp_column(df: pd.DataFrame, mapping: dict) -> Optional[str]:
    """Return the best timestamp column: mapped one, else the most date-like."""
    if mapping.get("Timestamp"):
        return mapping["Timestamp"]
    best, best_score = None, 0.0
    for col in df.columns:
        series = df[col]
        # Plain small-integer/float columns are metric values, not timestamps —
        # unless they look like compact date codes (YYYYMMDD...), which the
        # tolerant parser handles. Skip ordinary small numbers to avoid false
        # positives, but allow 8+ digit codes through.
        numeric = pd.to_numeric(series, errors="coerce")
        if numeric_share(series) >= 0.9:
            med = numeric.abs().median()
            looks_like_datecode = (
                not pd.isna(med) and 10_000_101 <= med <= 99_991_231_235_959
            )
            if (pd.isna(med) or med < 1_000_000_000) and not looks_like_datecode:
                continue
        parsed = parse_timestamps(series)
        score = parsed.notna().mean()
        if score > best_score:
            best, best_score = col, score
    return best if best_score >= 0.6 else None


def _numeric_columns(df: pd.DataFrame, exclude: set) -> list:
    cols = []
    for c in df.columns:
        if c in exclude:
            continue
        # Judged on the filled cells only, so sparse metrics are kept.
        if numeric_share(df[c]) >= 0.6:
            cols.append(c)
    return cols


@dataclass
class DetectionResult:
    """Outcome of analyzing an uploaded spreadsheet before cleaning."""
    layout: str                      # "long" or "wide"
    column_mapping: dict             # canonical -> actual column (or None)
    timestamp_column: Optional[str]
    device_column: Optional[str]
    interface_column: Optional[str] = None
    metric_columns: list = field(default_factory=list)   # wide: metric col names
    devices: list = field(default_factory=list)
    interfaces: list = field(default_factory=list)
    metrics: list = field(default_factory=list)          # final metric names
    warnings: list = field(default_factory=list)
    ok: bool = True
    error: Optional[str] = None


def detect_structure(df: pd.DataFrame) -> DetectionResult:
    """Analyze a raw dataframe and describe how it will be interpreted.

    Never raises for structural issues: returns ``ok=False`` with an ``error``
    instead, so the UI can report it gracefully.
    """
    mapping = _match_columns(df)
    ts_col = _detect_timestamp_column(df, mapping)
    warnings: list[str] = []

    if ts_col is None:
        return DetectionResult(
            layout="unknown", column_mapping=mapping, timestamp_column=None,
            device_column=mapping.get("Device_Name"),
            ok=False,
            error=("Could not find a date/time column. Make sure one column "
                   "contains timestamps."),
        )
    if mapping.get("Timestamp") is None:
        warnings.append(f"Auto-detected '{ts_col}' as the timestamp column.")

    device_col = mapping.get("Device_Name")
    if device_col is None:
        warnings.append(
            "No device column found; all rows will be grouped under device "
            "'All_Devices'."
        )

    interface_col = mapping.get("Interface")

    def _vals(col):
        return sorted(df[col].dropna().astype(str).unique()) if col else []

    devices = _vals(device_col) or ["All_Devices"]
    interfaces = _vals(interface_col) or [NO_INTERFACE]

    has_metric_col = mapping.get("Metric_Name") is not None
    has_value_col = mapping.get("Value") is not None

    if has_metric_col and has_value_col:
        # LONG layout.
        metrics = sorted(df[mapping["Metric_Name"]].dropna().astype(str).unique())
        if mapping.get("Unit") is None:
            warnings.append("No unit column found; units are read from metric "
                            "names where stated, otherwise left unspecified.")
        if interface_col:
            warnings.append(f"Interface column detected: '{interface_col}'.")
        return DetectionResult(
            layout="long", column_mapping=mapping, timestamp_column=ts_col,
            device_column=device_col, interface_column=interface_col,
            metrics=metrics, devices=devices, interfaces=interfaces,
            warnings=warnings,
        )

    # WIDE layout: each numeric column (other than value/device/interface/ts) is a metric.
    exclude = {ts_col}
    for extra_col in (device_col, interface_col):
        if extra_col:
            exclude.add(extra_col)
    for extra in ("Metric_Name", "Unit"):
        if mapping.get(extra):
            exclude.add(mapping[extra])
    metric_cols = _numeric_columns(df, exclude)

    if not metric_cols:
        return DetectionResult(
            layout="unknown", column_mapping=mapping, timestamp_column=ts_col,
            device_column=device_col, interface_column=interface_col, ok=False,
            error=("Found a timestamp but no numeric metric columns to analyze. "
                   "Expected either a Value column or one or more numeric metric "
                   "columns."),
        )

    msg = (f"Wide format detected: treating {len(metric_cols)} numeric column(s) "
           f"as metrics ({', '.join(metric_cols)}).")
    if interface_col:
        msg += f" Interface column detected: '{interface_col}'."
    warnings.append(msg)
    return DetectionResult(
        layout="wide", column_mapping=mapping, timestamp_column=ts_col,
        device_column=device_col, interface_column=interface_col,
        metric_columns=metric_cols, metrics=sorted(metric_cols),
        devices=devices, interfaces=interfaces, warnings=warnings,
    )


def to_canonical(df: pd.DataFrame, detection: DetectionResult) -> pd.DataFrame:
    """Reshape any supported layout into the canonical long-format columns."""
    if not detection.ok:
        raise ValueError(detection.error or "Unrecognized spreadsheet structure.")

    ts_col = detection.timestamp_column
    device_col = detection.device_column
    iface_col = detection.interface_column

    if detection.layout == "long":
        m = detection.column_mapping
        out = pd.DataFrame({
            "Timestamp": df[ts_col],
            "Device_Name": df[device_col].astype(str) if device_col else "All_Devices",
            "Interface": df[iface_col].astype(str) if iface_col else NO_INTERFACE,
            "Metric_Name": df[m["Metric_Name"]].astype(str),
            "Value": df[m["Value"]],
        })
        if m.get("Unit"):
            out["Unit"] = df[m["Unit"]].map(normalize_unit)
            # Rows with a blank unit cell fall back to the metric name.
            blank = out["Unit"] == ""
            out.loc[blank, "Unit"] = out.loc[blank, "Metric_Name"].map(_infer_unit)
        else:
            out["Unit"] = out["Metric_Name"].map(_infer_unit)
        return out[REQUIRED_COLUMNS]

    # wide -> melt
    id_vars = [ts_col] + [c for c in (device_col, iface_col) if c]
    melted = df.melt(
        id_vars=id_vars, value_vars=detection.metric_columns,
        var_name="Metric_Name", value_name="Value",
    )
    melted = melted.rename(columns={ts_col: "Timestamp"})
    if device_col:
        melted = melted.rename(columns={device_col: "Device_Name"})
    else:
        melted["Device_Name"] = "All_Devices"
    if iface_col:
        melted = melted.rename(columns={iface_col: "Interface"})
    else:
        melted["Interface"] = NO_INTERFACE
    melted["Device_Name"] = melted["Device_Name"].astype(str)
    melted["Interface"] = melted["Interface"].astype(str)
    melted["Metric_Name"] = melted["Metric_Name"].astype(str)
    melted["Unit"] = melted["Metric_Name"].map(_infer_unit)
    return melted[REQUIRED_COLUMNS]


# Resample options exposed to the UI, ordered fine -> coarse.
FREQ_OPTIONS = {
    "Minute": "min",
    "Hourly": "h",
    "Daily": "D",
    "Weekly": "W",
    "Monthly": "MS",
}

# Rank for comparing granularities (smaller = finer).
_FREQ_RANK = {"min": 0, "h": 1, "D": 2, "W": 3, "MS": 4}


def granularity_options(df: pd.DataFrame, detection: "DetectionResult") -> list:
    """Return granularity labels appropriate for the data's base interval.

    Only equal-or-coarser granularities than the detected sampling interval are
    offered, because you can aggregate up but not invent finer resolution.
    "Auto" is always offered first.
    """
    base = suggest_frequency(df, detection)
    base_rank = _FREQ_RANK.get(base, 2)
    labels = ["Auto"]
    for label, alias in FREQ_OPTIONS.items():
        if _FREQ_RANK[alias] >= base_rank:
            labels.append(label)
    return labels


def suggest_frequency(df: pd.DataFrame, detection: "DetectionResult") -> str:
    """Infer a sensible resample frequency from the median spacing of timestamps.

    Returns a pandas offset alias ("min", "h", "D", "W"). Falls back to "D".
    """
    ts_col = detection.timestamp_column
    if ts_col is None:
        return "D"
    ts = parse_timestamps(df[ts_col]).dropna().sort_values()
    # Collapse repeated timestamps (e.g. many interfaces share one date) so the
    # spacing reflects the sampling interval, not the row count per period.
    ts = ts.drop_duplicates()
    if len(ts) < 3:
        return "D"
    median_gap = ts.diff().dropna().median()
    if pd.isna(median_gap):
        return "D"
    secs = median_gap.total_seconds()
    span = (ts.max() - ts.min()).total_seconds() or 1.0

    # Choose a granularity giving enough points but not an explosion of them.
    if secs <= 90:                      # ~per-minute data
        chosen = "min"
    elif secs <= 90 * 60:               # ~per-hour data
        chosen = "h"
    elif secs <= 36 * 3600:             # ~per-day data
        chosen = "D"
    else:
        chosen = "W"

    # If the span is short, step finer so we still get >= a handful of points.
    order = ["W", "D", "h", "min"]
    approx_points = {"min": span / 60, "h": span / 3600,
                     "D": span / 86400, "W": span / 604800}
    while approx_points.get(chosen, 0) < 8 and chosen != "min":
        chosen = order[order.index(chosen) + 1]
    return chosen


def analyze_excel(file: FileLike) -> tuple[pd.DataFrame, DetectionResult]:
    """Load an Excel file and analyze its structure in one step.

    Returns the raw dataframe and a DetectionResult describing devices, metrics,
    layout and any warnings — intended to be shown to the user before cleaning.
    """
    raw = load_excel(file)
    return raw, detect_structure(raw)


# --------------------------------------------------------------------------- #
# Cleaning & aggregation
# --------------------------------------------------------------------------- #
def validate_schema(df: pd.DataFrame) -> None:
    """Ensure all required columns exist. Raise ValueError naming the first missing one."""
    for col in REQUIRED_COLUMNS:
        if col not in df.columns:
            raise ValueError(
                f"Missing required column '{col}'. "
                f"Expected columns: {', '.join(REQUIRED_COLUMNS)}."
            )


def clean_and_aggregate(df: pd.DataFrame, freq: str = "D") -> pd.DataFrame:
    """Clean and aggregate readings into a regular long-format time series.

    Accepts either the canonical schema or any layout recognizable by
    ``detect_structure`` (it will be reshaped automatically). Then:
      - parse Timestamp to datetime, drop unparseable rows
      - coerce Value to numeric, drop non-numeric
      - per (Device_Name, Metric_Name): resample to `freq`, mean-aggregate,
        time-interpolate gaps, and fill edges
      - keep each metric's Unit as stated in the data (unit column, value
        cell or metric name); "" when the data does not state one
    """
    # If it is not already canonical, try to reshape it flexibly.
    if not all(c in df.columns for c in REQUIRED_COLUMNS):
        detection = detect_structure(df)
        df = to_canonical(df, detection)

    out = df.copy()

    out["Timestamp"] = parse_timestamps(out["Timestamp"])
    out = out.dropna(subset=["Timestamp"])

    out["Unit"] = out["Unit"].map(normalize_unit)
    # A unit written in the value cell ("85%", "1.2 TB") fills a missing unit.
    values, cell_units = parse_numeric(out["Value"])
    out["Value"] = values
    missing = (out["Unit"] == "") & (cell_units != "")
    out.loc[missing, "Unit"] = cell_units[missing]
    out = out.dropna(subset=["Value"])

    out["Device_Name"] = out["Device_Name"].astype(str)
    out["Interface"] = out["Interface"].fillna(NO_INTERFACE).astype(str)
    out["Metric_Name"] = out["Metric_Name"].astype(str)
    if out.empty:
        raise ValueError("No valid rows remain after parsing Timestamp and Value.")

    frames: list[pd.DataFrame] = []
    keys = ["Device_Name", "Interface", "Metric_Name"]
    for (device, interface, metric), group in out.groupby(keys):
        unit = consolidate_unit(group["Unit"])
        series = (
            group.set_index("Timestamp")["Value"]
            .sort_index()
            .resample(freq)
            .mean()
        )
        # Time-interpolate interior gaps, fill the edges so the series is complete.
        series = series.interpolate(method="time").ffill().bfill()
        tidy = series.reset_index()
        tidy.columns = ["Timestamp", "Value"]
        tidy["Device_Name"] = device
        tidy["Interface"] = interface
        tidy["Metric_Name"] = metric
        tidy["Unit"] = unit
        frames.append(tidy)

    cleaned = pd.concat(frames, ignore_index=True)
    return cleaned[REQUIRED_COLUMNS]


def profile_dataframe(cleaned: pd.DataFrame, lang: str = "ID") -> pd.DataFrame:
    """Summarize a cleaned dataset: per device+interface+metric, points, stats.

    Column headers are localized via ``translations.t`` when available; falls
    back to English keys if the translation layer can't be imported.
    """
    try:
        from translations import t as _t
        def label(key, en):
            return _t(key, lang=lang)
    except Exception:  # noqa: BLE001 - keep the module importable standalone
        def label(key, en):
            return en

    cols = {
        "device": label("profile.device", "Device"),
        "interface": label("profile.interface", "Interface"),
        "metric": label("profile.metric", "Metric"),
        "unit": label("profile.unit", "Unit"),
        "points": label("profile.points", "Points"),
        "start": label("profile.start", "Start"),
        "end": label("profile.end", "End"),
        "min": label("profile.min", "Min"),
        "mean": label("profile.mean", "Mean"),
        "max": label("profile.max", "Max"),
    }
    rows = []
    keys = ["Device_Name", "Interface", "Metric_Name"]
    for (device, interface, metric), g in cleaned.groupby(keys):
        rows.append({
            cols["device"]: device,
            cols["interface"]: interface,
            cols["metric"]: metric,
            cols["unit"]: display_unit(g["Unit"].iloc[0]),
            cols["points"]: len(g),
            cols["start"]: g["Timestamp"].min(),
            cols["end"]: g["Timestamp"].max(),
            cols["min"]: round(float(g["Value"].min()), 4),
            cols["mean"]: round(float(g["Value"].mean()), 4),
            cols["max"]: round(float(g["Value"].max()), 4),
        })
    return pd.DataFrame(rows)


def get_series(df: pd.DataFrame, device: str, metric: str,
               interface: str = NO_INTERFACE) -> pd.Series:
    """Extract a time-indexed value Series for one device+interface+metric.

    The returned Series carries the metric unit in ``series.attrs['unit']`` and
    the device/interface in ``series.attrs``.
    """
    mask = (df["Device_Name"] == device) & (df["Metric_Name"] == metric)
    if "Interface" in df.columns and interface is not None:
        mask &= df["Interface"] == interface
    subset = df[mask]
    if subset.empty:
        raise ValueError(
            f"No data for device '{device}', interface '{interface}', "
            f"metric '{metric}'."
        )
    series = (
        subset.set_index("Timestamp")["Value"].sort_index().astype(float)
    )
    # Collapse any residual duplicate timestamps across the selection.
    series = series[~series.index.duplicated(keep="first")]
    series.name = metric
    series.attrs["unit"] = str(subset["Unit"].iloc[0])
    series.attrs["device"] = device
    series.attrs["interface"] = interface
    return series


def interfaces_for(df: pd.DataFrame, devices: list) -> list:
    """List interfaces present for the given device(s)."""
    sub = df[df["Device_Name"].isin(devices)] if devices else df
    return sorted(sub["Interface"].dropna().astype(str).unique())


def metrics_for(df: pd.DataFrame, devices: list, interfaces: list) -> list:
    """List metrics present for the given device(s) and interface(s)."""
    sub = df
    if devices:
        sub = sub[sub["Device_Name"].isin(devices)]
    if interfaces:
        sub = sub[sub["Interface"].isin(interfaces)]
    return sorted(sub["Metric_Name"].dropna().astype(str).unique())


def sample_dataframe(seed: int = 42) -> pd.DataFrame:
    """Generate a synthetic multi-device, multi-metric dataset for the demo."""
    rng = np.random.default_rng(seed)
    days = 90
    timestamps = pd.date_range(end=pd.Timestamp.today().normalize(), periods=days, freq="D")

    specs = [
        ("Host-01", "eth0", "CPU_Usage", "%", 35, 0.25, 6),
        ("Host-01", "eth0", "Memory_Usage", "%", 55, 0.30, 5),
        ("Host-02", "eth1", "CPU_Usage", "%", 48, 0.18, 7),
        ("Host-02", "eth1", "Bandwidth", "Mbps", 300, 1.6, 40),
        ("Switch-A", "Gi0/1", "Bandwidth", "Mbps", 420, 2.4, 55),
    ]

    rows = []
    t = np.arange(days)
    for device, interface, metric, unit, base, slope, noise in specs:
        seasonal = 4 * np.sin(2 * np.pi * t / 7.0)  # weekly seasonality
        trend = base + slope * t
        values = trend + seasonal + rng.normal(0, noise, size=days)
        if unit == "%":
            values = np.clip(values, 0, 100)
        for ts, v in zip(timestamps, values):
            rows.append(
                {
                    "Timestamp": ts,
                    "Device_Name": device,
                    "Interface": interface,
                    "Metric_Name": metric,
                    "Value": round(float(v), 2),
                    "Unit": unit,
                }
            )
    return pd.DataFrame(rows)
