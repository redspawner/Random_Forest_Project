"""All-LP training: patients outside the grey zone help the model learn but never enter the 90 % proof."""

import copy

import numpy as np
import pandas as pd
import pytest

from greyzone_rf.config import load_config
from greyzone_rf.data import in_grey_zone, prepare_table
from greyzone_rf.datacheck import check_data
from greyzone_rf.estimators import MODEL_TYPES
from greyzone_rf.model import _select_training_rows, outside_rows, train_model
from greyzone_rf.report import markdown_report
from greyzone_rf.synthetic import _chs_cache, real_clinical_base
from greyzone_rf.synthetic_v2 import simulate_memory_clinic_v3


@pytest.fixture(scope="module")
def grey_only():
    c = load_config()
    c["validation"].update(cv_repeats=2, inner_repeats=1, permutation_importance=False)
    return c


@pytest.fixture(scope="module")
def all_lp(grey_only):
    c = copy.deepcopy(grey_only)
    c["grey_zone"]["train_only_on_grey_zone"] = False
    return c


@pytest.fixture(scope="module")
def clinic():
    frame = simulate_memory_clinic_v3(500, 3, real_clinical_base(500, 3, chs=_chs_cache()))
    frame.insert(0, "patient_id", [f"C{i}" for i in range(500)])
    return frame


@pytest.fixture(scope="module")
def trained(clinic, grey_only, all_lp):
    data = prepare_table(clinic, grey_only, require_label=True)
    return [train_model(data, c, nested=True, model_type_name="logistic_regression") for c in (grey_only, all_lp)]


def test_default_is_grey_zone_only():
    assert load_config()["grey_zone"]["train_only_on_grey_zone"] is True


def test_evaluation_stays_in_the_grey_zone(trained, clinic, all_lp):
    base, more = trained
    n = base["report"]["cohort"]["n_train"]
    assert more["report"]["cohort"]["n_train"] == n < 300
    for b in trained:
        assert len(b["oof_scores"]) == b["report"]["nested"]["metrics"]["n"] == len(b["predictions"]) == n
        assert in_grey_zone(b["training_ptau217"], all_lp).all() and in_grey_zone(b["background"]["ptau217"], all_lp).all()
        assert max(c["n_called"] for c in b["report"]["threshold_curves"]["positive"]) <= n
    assert np.array_equal(base["oof_labels"], more["oof_labels"])
    assert not np.allclose(base["oof_scores"], more["oof_scores"])            # but they did change the learning
    cohort = more["report"]["cohort"]
    assert cohort["outside_learning"] > 100 and "outside_learning" not in base["report"]["cohort"]
    assert "Learning only" in markdown_report(more) and "Learning only" not in markdown_report(base)


def test_a_tested_patient_is_never_learnt_from_another_visit(clinic, all_lp):
    """Same patient with a grey-zone visit and a visit outside: only the grey-zone row is used."""
    grey = clinic[clinic["ptau217"].between(0.14, 0.43)].copy()
    later = grey.assign(ptau217=0.9)
    new = later.iloc[:2].assign(patient_id=["N1", "n1 "])                      # one new patient, two rows
    flagged = later.iloc[:1].assign(patient_id="F1", atypical_features=1)
    data = prepare_table(pd.concat([later, grey, new, flagged], ignore_index=True), all_lp, require_label=True)
    rows, _, _ = _select_training_rows(data, all_lp)
    outside = outside_rows(data, all_lp, rows)
    assert not {data.ids[i] for i in rows} & {data.ids[i] for i in outside}
    red_flag_only = set(later.loc[later["atypical_features"] == 1, "patient_id"])
    assert {data.ids[i] for i in outside} - red_flag_only == {"N1"}


def test_data_check_counts(clinic, grey_only, all_lp):
    data = prepare_table(clinic, all_lp, require_label=True)
    a, b = (dict(check_data(data, c)["patients"].itertuples(index=False, name=None)) for c in (grey_only, all_lp))
    learning = b["Used for learning only (outside the grey zone)"]
    assert "Used for learning only (outside the grey zone)" not in a
    assert a["Patients used for training"] == b["Patients used for training"]
    assert a["Excluded: outside the grey zone"] == b["Excluded: outside the grey zone"] + learning


@pytest.mark.parametrize("kind", MODEL_TYPES)
def test_every_model_type(clinic, all_lp, kind):
    c = copy.deepcopy(all_lp)
    c["validation"]["cv_repeats"] = 1
    b = train_model(prepare_table(clinic, c, require_label=True), c, nested=False, model_type_name=kind)
    assert b["report"]["cohort"]["outside_learning"] > 100
    warned = any("did not improve" in m for m in b["report"]["messages"])
    assert warned == (kind in {"random_forest", "extra_trees", "svm"})
