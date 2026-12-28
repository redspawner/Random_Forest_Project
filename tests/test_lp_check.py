"""Checks of the LP result (raw CSF values) and of the dates; they never reach the model."""

import copy
import datetime as dt
import io

import numpy as np
import openpyxl
import pandas as pd
import pytest

from greyzone_rf.config import ConfigError, load_config, validate_config
from greyzone_rf.data import parse_date, prepare_table
from greyzone_rf.datacheck import check_data, data_check_excel
from greyzone_rf.lp_check import CHECKS, lp_quality
from greyzone_rf.model import _select_training_rows, load_bundle, outside_rows, train_model
from greyzone_rf.predict import predict_prepared
from greyzone_rf.report import markdown_report
from greyzone_rf.synthetic import grey_zone_cohort
from greyzone_rf.template import build_template

DAY = dt.date(2025, 3, 4).toordinal()


@pytest.fixture
def cfg():
    c = load_config()
    c["lp_check"]["cutoffs"]["csf_ab42_ab40_ratio"]["value"] = 0.070          # example values, not recommendations
    c["lp_check"]["cutoffs"]["csf_ptau181"]["value"] = 50.0
    c["validation"].update(cv_repeats=1, inner_repeats=1, permutation_importance=False)
    return c


def quality(rows, cfg):
    data = prepare_table(pd.DataFrame([{"patient_id": i, "ptau217": 0.25, **r} for i, r in enumerate(rows)]), cfg)
    return lp_quality(data, cfg)


@pytest.mark.parametrize("value", ["04/03/2025", "4-3-2025", "04.03.25", "2025-03-04", "2025-03-04 10:30:00",
                                   dt.datetime(2025, 3, 4, 9), dt.date(2025, 3, 4), 45720, pd.Timestamp(2025, 3, 4)])
def test_date_formats_are_day_first(value):
    assert parse_date(value) == (DAY, None, None)


def test_bad_dates_are_reported():
    tomorrow = dt.date.today() + dt.timedelta(days=1)
    for value in ("31/02/2025", "03/25/2025", "março", 12, True, tomorrow, "01/01/1900"):
        assert parse_date(value)[2], value
    assert np.isnan(parse_date(None)[0]) and parse_date("")[2] is None


def test_amyloid_only_definition(cfg):
    q = quality([
        {"lp_result": "Positive", "csf_ab42_ab40_ratio": 0.050},                          # agrees
        {"lp_result": "Negative", "csf_ab42_ab40_ratio": 0.050},                          # contradicts
        {"lp_result": "Positive", "csf_ab42": 900, "csf_ab40": 10000},                    # 0.09, computed: contradicts
        {"lp_result": "Positive", "csf_ab42_ab40_ratio": 0.073},                          # within 10 %: borderline
        {"lp_result": "Negative", "csf_ab42_ab40_ratio": 0.077},                          # exactly 10 %: borderline
        {"lp_result": "Negative"}, {"lp_result": None, "csf_ab42_ab40_ratio": 0.050}], cfg)
    assert q["contradictory"].tolist() == [False, True, True, False, False, False, False]
    assert q["borderline"].tolist() == [False, False, False, True, True, False, False]
    assert not q["excluded"].any()                                                        # default: only flagged


def test_amyloid_and_tau_definition(cfg):
    cfg["lp_check"]["positive_requires"] = ["csf_ab42_ab40_ratio", "csf_ptau181"]
    values = [(0.05, 80), (0.05, 30), (0.09, 80), (0.05, 51), (0.09, 51), (0.05, None), (0.09, None)]
    q = quality([{"lp_result": "Positive", "csf_ab42_ab40_ratio": a, "csf_ptau181": t} for a, t in values], cfg)
    assert q["csf_result"].fillna(-1).tolist() == [1, 0, 0, -1, 0, -1, 0]
    assert q["borderline"].tolist() == [False, False, False, True, False, False, False]   # normal amyloid settles it


def test_no_cutoff_means_no_csf_check():
    c = load_config()
    assert all(rule["value"] is None for rule in c["lp_check"]["cutoffs"].values())       # none is invented
    data = prepare_table(pd.DataFrame([{"patient_id": 1, "ptau217": 0.2, "lp_result": "Negative",
                                        "csf_ab42_ab40_ratio": 0.01}]), c)
    assert not lp_quality(data, c)[list(CHECKS)].any(axis=None)
    assert any("were not checked" in p for p in check_data(data, c)["problems"])


def test_interval_both_directions(cfg):
    q = quality([{"lp_result": "Positive", "blood_date": a, "lp_date": b} for a, b in (
        ("01/01/2024", "29/06/2024"), ("01/01/2024", "30/06/2024"), ("30/06/2024", "01/01/2024"),
        ("01/01/2024", None))], cfg)
    assert q["days"][:3].tolist() == [180, 181, -181] and q["interval"].tolist() == [False, True, True, False]


def cohort(n=240, seed=5):
    frame = grey_zone_cohort(n, seed=seed, version=3, separation=2.0).astype(object)
    rng = np.random.RandomState(0)
    positive = frame["lp_result"].astype(str).str.startswith("P").to_numpy()
    frame["csf_ab42_ab40_ratio"] = np.where(positive, rng.uniform(0.030, 0.060, n), rng.uniform(0.080, 0.120, n))
    frame["blood_date"] = [dt.datetime(2022, 1, 1) + dt.timedelta(days=int(3 * i)) for i in range(n)]
    frame["lp_date"] = [d + dt.timedelta(days=20) for d in frame["blood_date"]]
    return frame


def test_exclusion_is_optional_and_counted(cfg):
    frame = cohort()
    frame["atypical_features"] = 0
    frame.loc[0, "csf_ab42_ab40_ratio"] = 0.070                                           # borderline
    frame.loc[1, "lp_date"] = frame.loc[1, "blood_date"] + dt.timedelta(days=400)         # too far apart
    wrong = "Negative" if str(frame.loc[2, "lp_result"]).startswith("P") else "Positive"
    frame.loc[2, "lp_result"] = wrong                                                     # contradictory
    data = prepare_table(frame, cfg, require_label=True)
    rows, counts, messages = _select_training_rows(data, cfg)
    assert len(rows) == 240 and [counts[f"lp_{c}"] for c in CHECKS] == [1, 1, 1] and counts["lp_quality_excluded"] == 0
    assert sum("were kept" in m for m in messages) == 3
    strict = copy.deepcopy(cfg)
    strict["lp_check"].update({c: "exclude" for c in CHECKS})
    rows, counts, messages = _select_training_rows(data, strict)
    assert rows.min() == 3 and len(rows) == 237 and counts["lp_quality_excluded"] == 3
    assert any("optimistic" in m for m in messages)
    result = check_data(data, strict)
    assert result["n_train"] == 237 and result["lp_checks"]["Excluded"].tolist() == ["yes"] * 3
    assert "LP checks" in pd.ExcelFile(io.BytesIO(data_check_excel(result))).sheet_names


def test_blood_test_closest_to_the_lp_is_used(cfg):
    frame = cohort(40)
    frame["atypical_features"] = 0
    early = frame.assign(blood_date=[d - dt.timedelta(days=90) for d in frame["blood_date"]])
    undated = frame.assign(blood_date=None)
    data = prepare_table(pd.concat([undated, early, frame], ignore_index=True), cfg, require_label=True)
    rows, counts, _ = _select_training_rows(data, cfg)
    assert rows.tolist() == list(range(80, 120)) and counts["repeated_patients"] == 80
    outside = copy.deepcopy(cfg)
    outside["grey_zone"]["train_only_on_grey_zone"] = False
    data.table["ptau217"] = 0.9
    assert outside_rows(data, outside, np.arange(0)).tolist() == list(range(80, 120))


def test_csf_and_dates_never_reach_the_model(cfg):
    frame = cohort()
    full = train_model(prepare_table(frame, cfg, require_label=True), cfg, nested=True, model_type_name="xgboost")
    bare = train_model(prepare_table(frame.drop(columns=["csf_ab42_ab40_ratio", "blood_date", "lp_date"]), cfg,
                                     require_label=True), cfg, nested=True, model_type_name="xgboost")
    assert not [f for f in full["features"] if f.startswith("csf_") or f.endswith("_date")]
    assert np.array_equal(full["oof_scores"], bare["oof_scores"]) and full["thresholds"] == bare["thresholds"]
    assert not {"blood_date", "lp_date"} & {*full["background"].columns, *full["predictions"].columns}
    for name in ("csf_ab42", "blood_date"):
        bad = copy.deepcopy(cfg)
        next(f for f in bad["features"] if f["name"] == name)["use_as_feature"] = True
        with pytest.raises(ConfigError, match="cannot be a model variable"):
            validate_config(bad)


def test_most_recent_patients_are_the_test(cfg):
    frame = cohort()
    frame["atypical_features"] = 0
    b = train_model(prepare_table(frame.sample(frac=1, random_state=1), cfg, require_label=True), cfg, nested=True,
                    model_type_name="logistic_regression")
    t = b["report"]["temporal"]
    assert (t["n_train"], t["n_test"], t["metrics"]["n"]) == (180, 60, 60)
    assert t["split"] == (dt.date(2022, 1, 1) + dt.timedelta(days=540)).strftime("%Y-%m")
    assert "Test on the most recent patients" in markdown_report(b)
    no_dates = train_model(prepare_table(frame.drop(columns=["blood_date"]), cfg, require_label=True), cfg, nested=True,
                           model_type_name="logistic_regression")
    assert no_dates["report"]["temporal"] is None and "most recent" not in markdown_report(no_dates)


def test_csf_columns_are_not_taken_for_plasma(cfg):
    p = prepare_table(pd.DataFrame([{"id": 1, "ptau217 (LCR)": 9.0, "ptau217 (pg/mL)": 0.25, "Aβ42 (LCR) pg/mL": 500,
                                     "Aβ40 [CSF]": 10000, "p-tau181 (LCR)": 60, "data_PL": "04/03/2025"}]), cfg)
    assert p.table["ptau217"][0] == 0.25 and np.isnan(p.table["ab42"][0]) and np.isnan(p.table["ab40"][0])
    assert p.table["csf_ab42_ab40_ratio"][0] == 0.05 and p.table["csf_ptau181"][0] == 60 and p.table["lp_date"][0] == DAY
    assert "ptau217 (LCR)" in p.unrecognized_columns
    label = prepare_table(pd.DataFrame([{"id": 1, "ptau217": 0.25, "lp_result (CSF)": "Positive"}]), cfg)
    assert label.labels[0] == 1


def test_classification_ignores_them(cfg):
    bundle = load_bundle("models/default_logistic_regression")
    frame = cohort(12).drop(columns=["lp_result"])
    frame["blood_date"] = "não sei"
    a = predict_prepared(bundle, prepare_table(frame, cfg))
    b = predict_prepared(bundle, prepare_table(frame.drop(columns=["blood_date", "lp_date", "csf_ab42_ab40_ratio"]), cfg))
    assert a["decision"].tolist() == b["decision"].tolist() and a["score"].tolist() == b["score"].tolist()


def test_template_example_row_is_valid(cfg):
    content = build_template(cfg)
    sheet = openpyxl.load_workbook(io.BytesIO(content))["Patients"]
    headers = [c.value for c in sheet[1]]
    assert "blood_date (dd/mm/yyyy)" in headers and "csf_ptau181 (pg/mL)" in headers
    p = prepare_table(pd.read_excel(io.BytesIO(content), sheet_name="Patients", dtype=object), cfg)
    assert not p.row_issues[0] and p.table["lp_date"][0] - p.table["blood_date"][0] == 19


def test_days_column_replaces_the_dates(cfg):
    data = prepare_table(pd.DataFrame([
        {"patient_id": "a", "ptau217": 0.25, "lp_result": "Positive", "days_blood_to_lp": 200},
        {"patient_id": "a", "ptau217": 0.26, "lp_result": "Positive", "days_blood_to_lp": -10},     # closest visit
        {"patient_id": "b", "ptau217": 0.25, "lp_result": "Negative", "days_blood_to_lp": None},
        {"patient_id": "c", "ptau217": 0.25, "lp_result": "Negative", "days_blood_to_lp": 5,        # the dates win
         "blood_date": "01/01/2024", "lp_date": "31/12/2024"}]), cfg)
    q = lp_quality(data, cfg)
    assert q["days"].fillna(-1).tolist() == [200, -10, -1, 365]
    assert q["interval"].tolist() == [True, False, False, True]
    assert _select_training_rows(data, cfg)[0].tolist() == [1, 2, 3]
    assert any("does not match the two dates" in p for p in check_data(data, cfg)["problems"])
    portuguese = prepare_table(pd.DataFrame([{"id": 1, "ptau217": 0.25, "dias_colheita_PL": 30}]), cfg)
    assert lp_quality(portuguese, cfg)["days"][0] == 30


def test_file_with_only_positive_negative_labels(cfg):
    frame = cohort().drop(columns=["csf_ab42_ab40_ratio", "blood_date", "lp_date"])
    data = prepare_table(frame, cfg, require_label=True)
    result = check_data(data, cfg)
    assert result["n_train"] >= 200 and len(result["lp_checks"]) == 0
    assert not any("LP" in p or "date" in p for p in result["problems"])
