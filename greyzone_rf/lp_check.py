"""Checks of the lumbar-puncture (LP) result itself and of the time between blood test and LP.

The LP result is the truth the model learns from and is judged by, so errors in it count as errors of the model
(docs/SMALL_COHORTS.md: 5 % wrong results nearly remove the benefit). When the training file has the raw CSF values
and/or the two dates, each row is checked against  config.yaml -> lp_check :

* contradictory  the CSF values clearly say the opposite of the LP result written in the file;
* borderline     a CSF value within ``borderline_margin`` of its cut-off decides the result;
* interval       blood test and LP further apart than ``max_days_blood_to_lp``.

Each check can only ``flag`` the patients or also ``exclude`` them from training. CSF values and dates are never
model variables (config.py refuses it): they come from the LP that the model is meant to avoid.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from .data import PreparedData

CHECKS = ("contradictory", "borderline", "interval")
ACTIONS = ("flag", "exclude")


def active_cutoffs(cfg: dict) -> dict[str, dict]:
    """The CSF markers that define a positive LP, if every one of them has a cut-off; otherwise {}."""
    section = cfg.get("lp_check") or {}
    cutoffs = section.get("cutoffs") or {}
    needed = section.get("positive_requires") or []
    if not needed or any((cutoffs.get(name) or {}).get("value") is None for name in needed):
        return {}
    return {name: cutoffs[name] for name in needed}


def csf_result(table: pd.DataFrame, cfg: dict) -> tuple[np.ndarray, np.ndarray]:
    """(result, borderline) from the CSF values: 1 = positive, 0 = negative, NaN = unknown or borderline.

    Positive = every required marker abnormal. Negative = at least one required marker clearly normal.
    """
    n = len(table)
    cutoffs = active_cutoffs(cfg)
    if not cutoffs:
        return np.full(n, np.nan), np.zeros(n, bool)
    margin = float((cfg["lp_check"]).get("borderline_margin") or 0.0)
    abnormal, normal, near = [], [], []
    for name, rule in cutoffs.items():
        value = table[name].to_numpy(float) if name in table else np.full(n, np.nan)
        cut = float(rule["value"])
        close = np.abs(value - cut) <= margin * cut + 1e-12 if margin else np.zeros(n, bool)
        beyond = value < cut if rule["abnormal"] == "below" else value > cut
        known = ~np.isnan(value)
        near.append(close & known)
        abnormal.append(beyond & known & ~close)
        normal.append(~beyond & known & ~close)
    abnormal, normal, near = (np.array(x) for x in (abnormal, normal, near))
    negative, positive = normal.any(axis=0), abnormal.all(axis=0)
    # borderline: no marker is missing or clearly normal, and at least one is too close to its cut-off
    borderline = ~negative & (abnormal | near).all(axis=0) & near.any(axis=0)
    result = np.where(positive, 1.0, np.where(negative, 0.0, np.nan))
    return result, borderline


def days_between(table: pd.DataFrame) -> np.ndarray:
    """LP date minus blood date, in days; without both dates, the days_blood_to_lp column (NaN = unknown)."""
    dates, given = _days_from_dates(table), _days_given(table)
    return np.where(np.isnan(dates), given, dates)


def days_disagree(table: pd.DataFrame) -> np.ndarray:
    """Rows where days_blood_to_lp is not what the two dates say (the dates are used). The sign is ignored."""
    return np.abs(np.abs(_days_from_dates(table)) - np.abs(_days_given(table))) > 1       # NaN -> False


def _days_from_dates(table: pd.DataFrame) -> np.ndarray:
    if "blood_date" not in table or "lp_date" not in table:
        return np.full(len(table), np.nan)
    return table["lp_date"].to_numpy(float) - table["blood_date"].to_numpy(float)


def _days_given(table: pd.DataFrame) -> np.ndarray:
    if "days_blood_to_lp" not in table:
        return np.full(len(table), np.nan)
    return table["days_blood_to_lp"].to_numpy(float)


def lp_quality(prepared: PreparedData, cfg: dict) -> pd.DataFrame:
    """One row per file row: csf_result, days, one True/False column per check, and ``excluded``."""
    section = cfg.get("lp_check") or {}
    result, borderline = csf_result(prepared.table, cfg)
    labels = np.full(prepared.n, np.nan) if prepared.labels is None else prepared.labels.to_numpy(float)
    days = days_between(prepared.table)
    limit = section.get("max_days_blood_to_lp")
    known = ~np.isnan(labels)
    out = pd.DataFrame({
        "csf_result": result,
        "days": days,
        "contradictory": known & ~np.isnan(result) & (result != labels),
        "borderline": known & borderline,
        "interval": known & (np.abs(np.nan_to_num(days)) > limit if limit is not None else np.zeros(prepared.n, bool)),
    })
    out["excluded"] = False
    for check in CHECKS:
        if section.get(check, "flag") == "exclude":
            out["excluded"] |= out[check]
    return out


def closest_first(rows: np.ndarray, days: np.ndarray) -> np.ndarray:
    """Rows ordered by |blood - LP| (unknown last, then file order): which visit of a patient is preferred."""
    gap = np.nan_to_num(np.abs(days[rows]), nan=np.inf)
    return rows[np.lexsort((rows, gap))]
