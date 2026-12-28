"""A realistic hospital export: Portuguese coding, repeated visits, laboratory text, Excel conversions."""

import copy
import datetime as dt
import io
import subprocess
from pathlib import Path

import numpy as np
import openpyxl
import pandas as pd
import pytest

from greyzone_rf.config import load_config
from greyzone_rf.data import DataError, load_patient_file, parse_apoe4, parse_label, parse_stage, prepare_table, read_table
from greyzone_rf.datacheck import check_data, data_check_excel
from greyzone_rf.estimators import MODEL_TYPES
from greyzone_rf.model import _select_training_rows, load_bundle, train_model
from greyzone_rf.predict import annotated_original, predict_prepared
from greyzone_rf.synthetic import grey_zone_cohort

ROOT = Path(__file__).resolve().parent.parent
PATIENT = {"patient_id": "P1", "ptau217": 0.25, "age": 75, "sex": "F", "egfr": 80, "triglycerides": 120,
           "hemoglobin": 13, "apoe4": 1, "hypertension": 1, "stroke": 0, "clinical_stage": "MCI", "bmi": 25,
           "sleep_apnea": 0}


@pytest.fixture(scope="module")
def cfg():
    return load_config()


@pytest.fixture(scope="module")
def fast(cfg):
    c = copy.deepcopy(cfg)
    c["validation"].update(cv_repeats=1, inner_repeats=1, permutation_importance=False)
    return c


def table(rows, cfg, **kwargs):
    return prepare_table(pd.DataFrame(rows), cfg, **kwargs)


def test_label_spellings(cfg):
    assert [parse_label(v) for v in ("Positiva", "A+T+", "DA", "+")] == [1, 1, 1, 1]
    assert [parse_label(v) for v in ("Negativa", "A-T-", "A−T+", "Não DA")] == [0, 0, 0, 0]
    assert np.isnan(parse_label("A+T-")) and np.isnan(parse_label("Indeterminado"))
    rows = [{**PATIENT, "patient_id": i, "lp_result": v} for i, v in enumerate(["+", "-", "−", None])]
    assert list(table(rows, cfg).labels[:3]) == [1, 0, 0] and np.isnan(table(rows, cfg).labels[3])
    alone = table([{**PATIENT, "patient_id": i, "lp_result": v} for i, v in enumerate(["Positivo", "-"])], cfg)
    assert np.isnan(alone.labels[1]) and any("'-'" in m for m in alone.messages)      # here "-" = no result


def test_clinical_diagnosis_is_never_the_lp_result(cfg):
    p = table([{"diagnosis": "AD", **PATIENT, "lp_result": "Negative"}], cfg)
    assert p.labels[0] == 0 and "diagnosis" in p.unrecognized_columns
    assert table([{"diagnosis": "AD", **PATIENT}], cfg).labels is None
    # the template name wins over an alias that comes first in the file
    assert table([{"csf": "Positive", **PATIENT, "lp_result": "Negative"}], cfg).labels[0] == 0


@pytest.mark.parametrize("value, alleles", [
    ("E3E4", 1), ("ε3ε4", 1), ("e4-e4", 2), ("34", 1), (33, 0), (44.0, 2), ("2", 2), ("1.0", 1),
    (dt.datetime(2026, 4, 3), 1), (dt.datetime(2026, 3, 4), 1), (dt.datetime(2026, 4, 4), 2)])
def test_apoe_spellings(value, alleles):
    assert parse_apoe4(value)[0] == alleles


def test_apoe_nonsense_is_still_rejected():
    assert all(parse_apoe4(v)[2] for v in (3, 35, "E5E4", dt.datetime(2026, 5, 4)))


def test_stage_descriptions():
    assert [parse_stage(v)[0] for v in ("DCL amnéstico", "aMCI", "Demência moderada", "Queixas subjetivas")] == [1, 1, 2, 0]
    for doubtful in ("sem demência", "DCL vs demência", "DCL?", "DCL com progressão para demência", "MCI/dementia"):
        assert parse_stage(doubtful)[2], doubtful


def test_sex_coded_homem_mulher(cfg):
    rows = [{**PATIENT, "patient_id": i, "sex": s, "hemoglobin": 12.5} for i, s in enumerate("HMM")]
    p = table(rows, cfg)
    assert list(p.table["sex"]) == [0, 1, 1] and list(p.table["anemia"]) == [1, 0, 0]
    mixed = table([{**PATIENT, "patient_id": i, "sex": s} for i, s in enumerate("HMF")], cfg)
    assert mixed.table["sex"][0] == 0 and np.isnan(mixed.table["sex"][1]) and mixed.table["sex"][2] == 1
    assert list(table([{**PATIENT, "sex": "M"}, {**PATIENT, "sex": "F"}], cfg).table["sex"]) == [0, 1]


def test_censored_egfr(cfg):
    p = table([{**PATIENT, "egfr": ">60", "creatinine": 0.6}, {**PATIENT, "egfr": ">60"},
               {**PATIENT, "egfr": "> 90"}], cfg)
    assert p.table["egfr"][0] > 90 and np.isnan(p.table["egfr"][1]) and p.table["egfr"][2] == 90
    assert not any(p.row_issues)


@pytest.mark.parametrize("encoding", ["cp1252", "utf-8", "utf-8-sig", "utf-16"])
def test_portuguese_csv_encodings(cfg, encoding):
    text = "id_doente;ptau217;hipertensão;estádio_clínico;resultado_PL\nP1;0,25;sim;Demência;Negativo\n"
    p = prepare_table(read_table(text.encode(encoding), "x.csv"), cfg)
    assert p.table["hypertension"][0] == 1 and p.table["clinical_stage"][0] == 2 and p.labels[0] == 0


def test_only_problems_in_variables_of_the_model_block_a_patient(cfg):
    bundle = load_bundle(ROOT / "models" / "default_logistic_regression")

    def decision(**changes):
        result = predict_prepared(bundle, table([{**PATIENT, **changes}], cfg))
        return result["decision"][0], result["notes"][0]

    plain = decision()[0]
    assert plain != "CHECK DATA"
    for extra in ({"tsh": "normal"}, {"mmse": "não fez"}, {"creatinine": 88}):    # eGFR itself is given
        assert decision(**extra)[0] == plain
        assert "ignored" in decision(**extra)[1]
    assert table([{**PATIENT, "mmse": "27/30"}], cfg).table["mmse"][0] == 27
    for problem in ({"triglycerides": 9999}, {"egfr": None, "creatinine": 88}, {"hemoglobin": 134},
                    {"atypical_features": "talvez"}, {"ptau217": None}):
        assert decision(**problem)[0] == "CHECK DATA", problem


def test_repeated_visits_and_red_flags_are_not_training_evidence(cfg, fast):
    frame = grey_zone_cohort(150, seed=3, version=3)
    once = prepare_table(frame, cfg, require_label=True)
    thrice = prepare_table(pd.concat([frame] * 3, ignore_index=True), cfg, require_label=True)
    a, b = (train_model(p, fast, nested=False, model_type_name="logistic_regression")["report"] for p in (once, thrice))
    assert a["cohort"]["n_train"] == b["cohort"]["n_train"]
    assert a["auc_model"]["value"] == b["auc_model"]["value"]
    assert b["cohort"]["repeated_patients"] == 2 * a["cohort"]["n_train"]

    once.table["atypical_features"] = 0.0
    once.table.loc[:9, "atypical_features"] = 1.0
    rows, excluded, _ = _select_training_rows(once, cfg)
    assert excluded["red_flag"] == 10 and len(rows) == 140 and rows.min() == 10


@pytest.mark.parametrize("kind", MODEL_TYPES)
def test_almost_empty_columns_do_not_crash_training(cfg, fast, kind):
    p = prepare_table(grey_zone_cohort(120, seed=1, version=3), cfg, require_label=True)
    p.table["triglycerides"] = np.nan
    p.table.loc[7, "triglycerides"] = 120.0                   # one value: dropped
    p.table["bmi"] = np.where(np.arange(p.n) < 12, 25.0 + np.arange(p.n) % 3, np.nan)     # 12 values: kept
    bundle = train_model(p, fast, nested=False, model_type_name=kind)
    assert "triglycerides" not in bundle["features"] and "bmi" in bundle["features"]
    assert any("triglycerides (1)" in m for m in bundle["report"]["messages"])


def test_data_check(cfg):
    frame = grey_zone_cohort(60, seed=5, version=3).astype(object)
    frame["creatinine"] = 88                                  # µmol/L instead of mg/dL
    frame = pd.concat([frame, frame.iloc[[0]]], ignore_index=True)
    frame.loc[60, "lp_result"] = "Negative" if str(frame.loc[0, "lp_result"]).startswith("P") else "Positive"
    result = check_data(prepare_table(frame, cfg), cfg)
    text = " ".join(result["problems"])
    assert "'creatinine': 61 of 61" in text and "mg/dL" in text
    assert "1 patient(s) appear on more than one row" in text and "different lumbar-puncture results" in text
    assert list(pd.ExcelFile(io.BytesIO(data_check_excel(result))).sheet_names) == [
        "Patients", "Columns", "Repeated patients", "LP checks", "Problems"]
    no_label = check_data(table([PATIENT], cfg), cfg)
    assert no_label["n_train"] == 0 and "cannot be used for training" in no_label["problems"][0]


def workbook(fill) -> bytes:
    book = openpyxl.Workbook()
    fill(book, book.active)
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def test_title_rows_and_other_sheets(cfg):
    """Table below a title, on the second sheet: found, and the predictions go to the right rows."""
    def fill(book, sheet):
        sheet.append(["Notas sobre o ficheiro: p-tau217"])
        data = book.create_sheet("Dados")
        data.append(["Coorte 2026"])
        data.append([])
        data.append(list(PATIENT))
        data.append(list(PATIENT.values()))
        data.append([])
        data.append(["P2", *list(PATIENT.values())[1:]])

    bundle = load_bundle(ROOT / "models" / "default_logistic_regression")
    p = load_patient_file(workbook(fill), cfg, filename="x.xlsx")
    assert p.ids == ["P1", "P2"] and p.table["ptau217"].tolist() == [0.25, 0.25]
    result = predict_prepared(bundle, p)
    sheet = openpyxl.load_workbook(io.BytesIO(annotated_original(result, p, bundle)))["Dados"]
    column = [c.value for c in sheet[3]].index("AI decision") + 1
    assert [bool(sheet.cell(r, column).value) for r in range(1, 7)] == [False, False, True, True, False, True]
    assert sheet.cell(6, 1).value == "P2" and sheet.cell(6, column).value == result["decision"][1]


@pytest.mark.parametrize("prefix", ["", "sep=;\n", "Coorte 2026;;\n\n"])
def test_csv_first_lines(cfg, prefix):
    p = load_patient_file((prefix + "id;ptau217;idade\nP1;0,25;70\nP2;0,30;71\n").encode(), cfg, filename="a.csv")
    assert p.ids == ["P1", "P2"] and p.table["ptau217"].tolist() == [0.25, 0.30]


def test_unreadable_file_gives_a_clear_error(cfg):
    for content in (b"", b"hello"):
        with pytest.raises(DataError, match="could not be read"):
            load_patient_file(content, cfg, filename="x.xlsx")


def test_conflicting_columns_are_refused(cfg):
    with pytest.raises(DataError, match="different values"):
        table([{**PATIENT, "ptau217 (repeat)": 0.41}], cfg)
    assert table([{**PATIENT, "ptau217 (pg/mL)": 0.25}], cfg).n == 1                    # same values: accepted
    with pytest.raises(DataError, match="different values"):
        load_patient_file(b"id,ptau217,ptau217\nP1,0.25,0.30\n", cfg, filename="a.csv")
    with pytest.raises(DataError, match="different values"):
        table([{**PATIENT, "lp": "Positive", "csf": "Negative"}], cfg)


def test_personal_data_and_missing_ids_are_reported(cfg):
    rows = [{**PATIENT, "patient_id": None, "Nome": "x", "Data de Nascimento": "1950"}]
    text = " ".join(check_data(table(rows, cfg), cfg)["problems"])
    assert "Nome, Data de Nascimento" in text and "1 row(s) have no patient identifier" in text


def test_real_data_cannot_reach_git(cfg, tmp_path):
    from greyzone_rf.default_model import PrivacyError, train_default

    real = copy.deepcopy(cfg)
    real["default_model"]["training_file"] = str(tmp_path / "coimbra.xlsx")
    with pytest.raises(PrivacyError):
        train_default(real)
    if not (ROOT / ".git").exists():
        pytest.skip("not a git checkout")
    for path in ("coimbra.xlsx", "coimbra.csv", "examples/coimbra.xlsx", "data/default_training/coimbra.xlsx",
                 "data/synthetic/coimbra.xlsx", "data/real/coimbra.xlsx", "models/default_coimbra/model.joblib",
                 "models/private/model.joblib", "outputs/data_check.xlsx"):
        assert subprocess.run(["git", "check-ignore", "-q", path], cwd=ROOT).returncode == 0, path
    tracked = subprocess.run(["git", "ls-files", "-ci", "--exclude-standard"], cwd=ROOT, capture_output=True, text=True)
    assert tracked.stdout == ""
