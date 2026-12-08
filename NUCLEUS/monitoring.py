"""monitoring.py — how the Monitoring module splits a stream into charts.

One chart per device or per compared entity:

* A usage metric and its capacity metric form one chart for that entity
  (``GTI_HPE-A_Usage`` + ``GTI_HPE-A_Capacity`` -> chart "GTI HPE-A"), when both
  belong to the same device / interface and share a unit.
* Every other metric is drawn in its device's chart (``SW-1`` with
  ``CPU_Usage`` and ``Memory_Usage`` -> chart "SW-1"), interfaces as lines.

The module has no Streamlit dependency, so it is unit-testable in isolation.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

import data_loader
import insight_report

NO_DEVICE = "All_Devices"          # data_loader's device when there is none

_ROLE_WORDS = {w.lower() for w in insight_report._USAGE_WORDS + insight_report._CAPACITY_WORDS}
_UNIT_WORDS = {"tb", "gb", "mb", "kb", "pct", "percent", "percentage", "%"}


@dataclass
class Line:
    interface: str
    metric: str
    label: str                     # short name inside its chart
    role: str = "metric"           # "usage", "capacity" or "metric"


@dataclass
class ChartGroup:
    device: str
    entity: str = ""               # compared entity ("GTI HPE-A"), "" for a device chart
    interface: str = ""
    lines: list = field(default_factory=list)

    @property
    def pair(self) -> Optional[tuple]:
        """(usage line, capacity line) when this chart compares the two."""
        usage = next((l for l in self.lines if l.role == "usage"), None)
        cap = next((l for l in self.lines if l.role == "capacity"), None)
        return (usage, cap) if usage and cap else None

    def title(self, other_label: str = "") -> str:
        parts = []
        if self.device != NO_DEVICE:
            parts.append(self.device)
        if self.interface and self.interface != data_loader.NO_INTERFACE:
            parts.append(self.interface)
        if self.entity:
            parts.append(self.entity)
        if not parts:
            parts.append(other_label or self.device)
        return " · ".join(parts)


def _tokens(metric: str) -> list:
    return [t for t in re.split(r"[_\s]+", str(metric)) if t]


def entity_name(metric: str) -> str:
    """Name of what a usage / capacity metric measures:
    ``GTI_HPE-A_Usage_TB`` -> ``GTI HPE-A``."""
    kept = [t for t in _tokens(metric)
            if t.lower() not in _ROLE_WORDS and t.lower().strip("()") not in _UNIT_WORDS]
    return " ".join(kept) or str(metric)


def short_label(metric: str, entity: str) -> str:
    """The part of the name that is not the entity: ``Usage``, ``Capacity``."""
    taken = set(_tokens(entity.replace(" ", "_")))
    rest = [t for t in _tokens(metric)
            if t not in taken and t.lower().strip("()") not in _UNIT_WORDS]
    return " ".join(rest) or str(metric).replace("_", " ")


def group_series(df: pd.DataFrame) -> list:
    """Chart groups for a cleaned frame (data_loader canonical columns).

    Pair charts come first (sorted by entity), then one chart per device for
    the metrics that are not part of a pair.
    """
    if df.empty:
        return []
    units = {key: data_loader.consolidate_unit(g["Unit"])
             for key, g in df.groupby(["Device_Name", "Interface", "Metric_Name"])}
    pair_groups, device_groups = [], {}
    for device in sorted(df["Device_Name"].unique()):
        dev = df[df["Device_Name"] == device]
        for iface in sorted(dev["Interface"].unique()):
            metrics = sorted(dev.loc[dev["Interface"] == iface, "Metric_Name"].unique())
            used = set()
            for metric in metrics:
                if metric in used:
                    continue
                cap = insight_report.capacity_metric_for(metric, metrics)
                if not cap or cap in used:
                    continue
                if units[(device, iface, metric)] != units[(device, iface, cap)]:
                    continue                 # never compare different units
                entity = entity_name(metric)
                pair_groups.append(ChartGroup(device, entity, iface, [
                    Line(iface, metric, short_label(metric, entity), "usage"),
                    Line(iface, cap, short_label(cap, entity), "capacity"),
                ]))
                used |= {metric, cap}
            for metric in metrics:
                if metric in used:
                    continue
                label = metric.replace("_", " ")
                if iface and iface != data_loader.NO_INTERFACE:
                    label = f"{iface} · {label}"
                device_groups.setdefault(device, ChartGroup(device)).lines.append(
                    Line(iface, metric, label))
    pair_groups.sort(key=lambda g: (g.device, g.entity.lower(), g.interface))
    return pair_groups + [device_groups[d] for d in sorted(device_groups)]
