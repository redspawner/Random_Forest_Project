"""Training of the grey-zone model (Random Forest or another algorithm) and selection of the safe thresholds.

Procedure (what "training" means here)
--------------------------------------
1. Keep grey-zone patients with a lumbar-puncture (LP) result: one row per patient (repeated visits would
   leak between training and test folds and count the same evidence twice) and no red-flag patients (the
   model is never applied to them, so they must not count as evidence or as LPs avoided).
2. Repeated stratified K-fold cross-validation: every patient gets an
   out-of-fold (OOF) model score from models that never saw them.
3. On those OOF scores choose two thresholds:
      score >= T_pos -> POSITIVE   (PPV >= target, by default proven with 95% confidence)
      score <= T_neg -> NEGATIVE   (NPV >= target, idem)
      otherwise      -> INCONCLUSIVE -> lumbar puncture
4. Fit the final model on all training patients (used for new patients).
   The algorithm is chosen with cfg["model_type"] (see estimators.py); everything else is identical.
5. (Optional, default on) Nested cross-validation: repeat steps 2-4 inside
   each outer fold and apply the result to the held-out outer fold. This is an
   honest estimate of how many LPs the procedure saves and how often it is wrong.
"""

from __future__ import annotations

import datetime as dt
import json
import platform
from collections import Counter
from pathlib import Path
from typing import Callable

import joblib
from joblib import Parallel, delayed
import numpy as np
import pandas as pd
import sklearn
from sklearn.inspection import permutation_importance
from sklearn.metrics import roc_auc_score, roc_curve
from sklearn.model_selection import RepeatedStratifiedKFold, StratifiedKFold

from .config import config_snapshot, model_feature_names
from .data import PreparedData, in_grey_zone, patient_key
from .estimators import DEFAULT_TYPE, build_estimator, model_label, model_type
from .explain import background_sample
from .lp_check import CHECKS, closest_first, lp_quality
from .resampling import resample
from .i18n import column_name
from .i18n import tr as translate
from .stats import (INCONCLUSIVE, apply_thresholds, bootstrap_auc_ci, minimum_calls_needed,
                    select_threshold, triage_metrics)

FORMAT_VERSION = 1
MIN_PER_CLASS = 5
MIN_TEMPORAL_TEST = 20                    # smallest group of recent patients worth testing on
NO_ALL_LP_GAIN = {"random_forest", "extra_trees", "svm"}     # simulations in docs/SMALL_COHORTS.md
MIN_OBSERVED, MIN_OBSERVED_FRACTION = 10, 0.05      # a variable needs this many values to be used
Progress = Callable[[float, str], None] | None


class TrainingError(ValueError):
    pass


class _Counter:
    def __init__(self, total: int, callback: Progress):
        self.total, self.done, self.callback = max(total, 1), 0, callback

    def step(self, message: str) -> None:
        self.done += 1
        if self.callback:
            self.callback(min(self.done / self.total, 1.0), message)


def build_forest(cfg: dict, seed: int, n_jobs: int | None = None):
    """The configured model (name kept for backward compatibility; see estimators.build_estimator)."""
    return build_estimator(cfg, seed, n_jobs=n_jobs)


def _n_folds(y: np.ndarray, requested: int) -> int:
    smallest = int(min(np.sum(y == 0), np.sum(y == 1)))
    return max(2, min(int(requested), smallest))


def _workers(cfg: dict) -> int:
    return int(cfg["random_forest"].get("n_jobs", -1) or 1)


def missing_fraction(X: pd.DataFrame) -> np.ndarray:
    return X.isna().mean(axis=1).to_numpy()


def decide(scores, X: pd.DataFrame, thresholds: dict, max_missing: float) -> np.ndarray:
    decisions = apply_thresholds(scores, thresholds["positive"], thresholds["negative"])
    decisions[missing_fraction(X) > max_missing] = INCONCLUSIVE
    return decisions


def _with_augmentation(X_train: pd.DataFrame, y_train: np.ndarray, aug) -> tuple[pd.DataFrame, np.ndarray]:
    """Add the learning-only patients (synthetic augmentation, LP patients outside the grey zone) to a TRAINING
    set. They are never used to test or to choose thresholds: the PPV/NPV proof stays on real grey-zone patients."""
    if aug is None:
        return X_train, y_train
    X_aug, y_aug = aug
    return (pd.concat([X_train, X_aug[X_train.columns]], ignore_index=True), np.r_[y_train, y_aug])


def _training_set(X_train, y_train, aug, cfg, seed):
    """Training data of one fit: real patients (+ augmentation) (+ resampling). Never used for testing."""
    X_t, y_t = _with_augmentation(X_train, y_train, aug)
    return resample(X_t, y_t, cfg, seed)


def _fit_fold(X, y, train, test, cfg, seed, importance, aug=None):
    """One cross-validation fit (runs in a worker process)."""
    forest = build_forest(cfg, seed, n_jobs=1).fit(*_training_set(X.iloc[train], y[train], aug, cfg, seed))
    scores = forest.predict_proba(X.iloc[test])[:, 1]
    imp = None
    if importance:
        imp = permutation_importance(forest, X.iloc[test], y[test], scoring="roc_auc",
                                     n_repeats=5, random_state=seed).importances_mean
    return test, scores, imp


def out_of_fold_scores(X, y, cfg, n_repeats, seed, importance=False, counter=None, parallel=True, aug=None) -> dict:
    folds = _n_folds(y, cfg["validation"]["cv_folds"])
    splitter = RepeatedStratifiedKFold(n_splits=folds, n_repeats=n_repeats, random_state=seed)
    splits = list(splitter.split(X, y))
    tasks = (delayed(_fit_fold)(X, y, tr, te, cfg, seed + k, importance and k < folds, aug)
             for k, (tr, te) in enumerate(splits))
    runner = Parallel(n_jobs=_workers(cfg) if parallel else 1, return_as="generator")
    per_repeat = np.full((n_repeats, len(y)), np.nan)
    importances = []
    for k, (test, scores, imp) in enumerate(runner(tasks)):
        per_repeat[k // folds, test] = scores
        if imp is not None:
            importances.append(imp)
        if counter:
            counter.step(translate("Cross-validation: fit {k}/{n}", k=k + 1, n=len(splits)))
    out = {"scores": per_repeat.mean(axis=0), "folds": folds, "repeats": n_repeats,
           "repeat_aucs": [float(roc_auc_score(y, row)) for row in per_repeat]}
    if importances:
        stack = np.vstack(importances)
        out["importance"] = pd.DataFrame({
            "feature": list(X.columns),
            "mean_auc_decrease": stack.mean(axis=0),
            "sd": stack.std(axis=0),
        }).sort_values("mean_auc_decrease", ascending=False).reset_index(drop=True)
    return out


def fit_procedure(X, y, cfg, n_repeats, seed, importance=False, counter=None, parallel=True, aug=None) -> dict:
    """Steps 2-4 of the module docstring on (X, y)."""
    dec = cfg["decision"]
    oof = out_of_fold_scores(X, y, cfg, n_repeats, seed, importance, counter, parallel, aug)
    kwargs = dict(use_bound=bool(dec["use_confidence_bound"]), confidence=float(dec["confidence_level"]),
                  min_calls=int(dec["min_calls_per_side"]))
    # Evidence = patients the model may really be used for (too much missing data -> always INCONCLUSIVE)
    usable = missing_fraction(X) <= float(dec["max_missing_fraction"])
    sel_pos = select_threshold(oof["scores"][usable], y[usable], "positive", float(dec["target_ppv"]), **kwargs)
    sel_neg = select_threshold(oof["scores"][usable], y[usable], "negative", float(dec["target_npv"]), **kwargs)
    forest = build_forest(cfg, seed, n_jobs=None if parallel else 1).fit(*_training_set(X, y, aug, cfg, seed))
    if counter:
        counter.step(translate("Fitting the final model"))
    thresholds = {
        "positive": sel_pos["chosen"]["threshold"] if sel_pos["chosen"] else None,
        "negative": sel_neg["chosen"]["threshold"] if sel_neg["chosen"] else None,
    }
    return {"model": forest, "thresholds": thresholds, "selection_positive": sel_pos,
            "selection_negative": sel_neg, "oof": oof}


def _outer_fold(X, y, train, test, cfg, seed, aug=None):
    """One outer fold of the nested cross-validation (runs in a worker process)."""
    proc = fit_procedure(X.iloc[train].reset_index(drop=True), y[train], cfg, int(cfg["validation"]["inner_repeats"]),
                         seed, parallel=False, aug=aug)
    scores = proc["model"].predict_proba(X.iloc[test])[:, 1]
    decisions = decide(scores, X.iloc[test], proc["thresholds"], float(cfg["decision"]["max_missing_fraction"]))
    return test, scores, decisions, proc["thresholds"]


def nested_evaluation(X, y, cfg, seed, counter=None, aug=None) -> dict:
    folds = _n_folds(y, cfg["validation"]["outer_folds"])
    outer = StratifiedKFold(n_splits=folds, shuffle=True, random_state=seed + 1000)
    splits = list(outer.split(X, y))
    tasks = (delayed(_outer_fold)(X, y, tr, te, cfg, seed + 100 * (k + 1), aug) for k, (tr, te) in enumerate(splits))
    scores = np.full(len(y), np.nan)
    decisions = np.full(len(y), INCONCLUSIVE)
    fold_thresholds = [None] * folds
    runner = Parallel(n_jobs=_workers(cfg), return_as="generator")
    for k, (test, s, d, thr) in enumerate(runner(tasks)):
        scores[test], decisions[test], fold_thresholds[k] = s, d, thr
        if counter:
            counter.step(translate("Nested validation: outer fold {k}/{n}", k=k + 1, n=folds))
    return {"scores": scores, "decisions": decisions, "fold_thresholds": fold_thresholds,
            "outer_folds": folds,
            "metrics": triage_metrics(y, decisions, float(cfg["decision"]["confidence_level"]))}


def _select_training_rows(prepared: PreparedData, cfg: dict) -> tuple[np.ndarray, dict, list[str]]:
    if prepared.labels is None:
        raise TrainingError(translate("The training file has no lumbar-puncture result column."))
    labels = prepared.labels.to_numpy(float)
    ptau = prepared.table["ptau217"].to_numpy(float)
    has_label = ~np.isnan(labels)
    has_ptau = ~np.isnan(ptau)
    grey = in_grey_zone(ptau, cfg)
    keep = has_label & has_ptau
    exclusions = {
        "rows_in_file": prepared.n,
        "missing_lp_result": int(np.sum(~has_label)),
        "missing_ptau217": int(np.sum(has_label & ~has_ptau)),
        "outside_grey_zone": 0,
        "red_flag": 0,
        "repeated_patients": 0,
    }
    messages = []
    # Always: scores, thresholds and validation concern grey-zone patients only (see also outside_rows)
    outside = keep & ~grey
    exclusions["outside_grey_zone"] = int(outside.sum())
    if outside.any() and cfg["grey_zone"]["train_only_on_grey_zone"]:
        messages.append(translate("{n} patient(s) with p-tau217 outside the grey zone were excluded from "
                                  "training.", n=int(outside.sum())))
    keep &= grey
    flags = [c for c in cfg["decision"].get("red_flags") or [] if c in prepared.table.columns]
    if flags:
        flagged = (prepared.table[flags] == 1).any(axis=1).to_numpy()
        exclusions["red_flag"] = int((keep & flagged).sum())
        keep &= ~flagged
    quality = lp_quality(prepared, cfg)
    section = cfg.get("lp_check") or {}
    for check in CHECKS:                                # doubtful LP results, blood and LP too far apart
        n = int((keep & quality[check].to_numpy()).sum())
        exclude = section.get(check, "flag") == "exclude"
        exclusions[f"lp_{check}"] = n
        exclusions[f"lp_{check}_excluded"] = n if exclude else 0
        if n:
            messages.append(_quality_message(check, n, exclude, section))
    exclusions["lp_quality_excluded"] = int((keep & quality["excluded"].to_numpy()).sum())
    keep &= ~quality["excluded"].to_numpy()
    seen: set[str] = set()
    for i in closest_first(np.flatnonzero(keep), quality["days"].to_numpy()):   # best usable row of each patient
        key = patient_key(prepared.ids[i])
        if key in seen:
            keep[i] = False
            exclusions["repeated_patients"] += 1
        seen.add(key)
    if exclusions["repeated_patients"]:
        messages.append(translate("{n} repeated row(s) of the same patient_id were excluded: only one row of each "
                                  "patient is used (the blood test closest to the lumbar puncture if the dates are "
                                  "given, otherwise the first).", n=exclusions["repeated_patients"]))
    if exclusions["missing_lp_result"]:
        messages.append(translate("{n} row(s) without a usable LP result were excluded.",
                                  n=exclusions["missing_lp_result"]))
    if exclusions["missing_ptau217"]:
        messages.append(translate("{n} row(s) without p-tau217 were excluded.", n=exclusions["missing_ptau217"]))
    return np.flatnonzero(keep), exclusions, messages


def _quality_message(check: str, n: int, excluded: bool, section: dict) -> str:
    done = (translate("They were excluded from training.") if excluded else
            translate("They were kept (config.yaml: lp_check.{check} = flag).", check=check))
    if check == "contradictory":
        text = translate("{n} patient row(s) have CSF values that contradict their LP result.", n=n)
    elif check == "borderline":
        text = translate("{n} patient row(s) have a borderline LP result (CSF within {m:.0%} of the cut-off).", n=n,
                         m=float(section.get("borderline_margin") or 0))
        if excluded:
            done += " " + translate("The validation therefore describes patients with a clear LP result and is "
                                    "optimistic for the others.")
    else:
        text = translate("{n} patient row(s) have more than {d} days between the blood test and the lumbar puncture.",
                         n=n, d=section.get("max_days_blood_to_lp"))
    return f"{text} {done}"


def outside_rows(prepared: PreparedData, cfg: dict, rows: np.ndarray) -> np.ndarray:
    """LP patients OUTSIDE the grey zone used for learning only (grey_zone.train_only_on_grey_zone: false).

    They enlarge the training part of every fit, never a test fold, a threshold or the nested estimate: they are
    easier to classify and would inflate the PPV/NPV proof. A patient who also has a grey-zone row in ``rows`` is
    left out, otherwise the model could learn the LP result of a patient it is tested on.
    """
    if cfg["grey_zone"]["train_only_on_grey_zone"]:
        return np.arange(0)
    labels = prepared.labels.to_numpy(float)
    ptau = prepared.table["ptau217"].to_numpy(float)
    keep = ~np.isnan(labels) & ~np.isnan(ptau) & ~in_grey_zone(ptau, cfg)
    for flag in cfg["decision"].get("red_flags") or []:
        if flag in prepared.table.columns:
            keep &= (prepared.table[flag] != 1).to_numpy()
    quality = lp_quality(prepared, cfg)
    keep &= ~quality["excluded"].to_numpy()
    seen = {patient_key(prepared.ids[i]) for i in rows}
    out = []
    for i in closest_first(np.flatnonzero(keep), quality["days"].to_numpy()):
        key = patient_key(prepared.ids[i])
        if key not in seen:
            seen.add(key)
            out.append(i)
    return np.array(sorted(out), dtype=int)


def temporal_evaluation(X, y, dates, cfg, seed, aug=None, outside=None) -> dict | None:
    """Repeat the whole procedure on the earlier patients and apply it to the most recent ones.

    Closer to real use than a random split: laboratories, referral habits and patients change with time. ``dates`` are
    the blood-test dates (day numbers). ``outside`` = (X, y, dates) of the learning-only LP patients; those tested on
    or after the split date are not used. None when there are too few dated patients.
    """
    fraction = float(cfg["validation"].get("temporal_test_fraction") or 0)
    dated = np.flatnonzero(~np.isnan(dates))
    if fraction <= 0 or len(dated) < 0.5 * len(y):
        return None
    split = np.quantile(dates[dated], 1 - fraction, method="higher")
    old, new = dated[dates[dated] < split], dated[dates[dated] >= split]
    if len(new) < MIN_TEMPORAL_TEST or min(np.bincount(y[old], minlength=2)) < MIN_PER_CLASS or len(set(y[new])) < 2:
        return None
    if outside is not None:
        before = outside[2] < split                                   # unknown date (NaN) -> False
        extra = outside[0][before], outside[1][before]
        aug = extra if aug is None else (pd.concat([aug[0], extra[0]], ignore_index=True), np.r_[aug[1], extra[1]])
    if aug is not None and len(aug[1]) == 0:
        aug = None
    proc = fit_procedure(X.iloc[old].reset_index(drop=True), y[old], cfg, int(cfg["validation"]["inner_repeats"]),
                         seed + 7, aug=aug)
    scores = proc["model"].predict_proba(X.iloc[new])[:, 1]
    decisions = decide(scores, X.iloc[new], proc["thresholds"], float(cfg["decision"]["max_missing_fraction"]))
    auc, ci = bootstrap_auc_ci(y[new], scores, seed=seed)
    return {"n_train": len(old), "n_test": len(new), "split": dt.date.fromordinal(int(split)).strftime("%Y-%m"),
            "prevalence_train": float(y[old].mean()), "prevalence_test": float(y[new].mean()),
            "auc": {"value": auc, "ci": ci}, "thresholds": proc["thresholds"],
            "metrics": triage_metrics(y[new], decisions, float(cfg["decision"]["confidence_level"]))}


def usable_features(table: pd.DataFrame, candidates: list[str]) -> list[str]:
    """Variables with enough observed values and at least two different ones (p-tau217 is always kept)."""
    needed = max(MIN_OBSERVED, MIN_OBSERVED_FRACTION * len(table))
    return [f for f in candidates if f == "ptau217" or (table[f].notna().sum() >= needed and table[f].nunique() > 1)]


def _augmentation_name(cfg: dict, augmentation) -> str:
    if augmentation is not None:
        return "uploaded file"
    return str((cfg.get("augmentation") or {}).get("file", ""))


def _augmentation_data(cfg: dict, features: list[str], n_real: int, seed: int, augmentation=None):
    """Extra TRAINING patients for small cohorts (config.yaml -> augmentation), or None.

    The augmentation patients (e.g. literature-based synthetic patients) only enlarge the training sets
    of every fit. Cross-validation folds, out-of-fold scores, threshold selection and the nested estimate
    use the real patients only, so the PPV/NPV proof is never based on synthetic patients.
    Their number is capped at ``ratio`` x the number of real patients.
    """
    section = cfg.get("augmentation") or {}
    if augmentation is None:
        if not section.get("enabled"):
            return None
        from .config import PROJECT_ROOT
        from .data import load_patient_file

        augmentation = load_patient_file(PROJECT_ROOT / section["file"], cfg, require_label=True)
    labels = augmentation.labels.to_numpy(float)
    ptau = augmentation.table["ptau217"].to_numpy(float)
    keep = ~np.isnan(labels) & ~np.isnan(ptau) & in_grey_zone(ptau, cfg)
    table = augmentation.table[keep].reset_index(drop=True)
    y_aug = labels[keep].astype(int)
    k = min(len(y_aug), int(round(float(section.get("ratio", 1.0)) * n_real)))
    if k == 0:
        return None
    idx = np.random.default_rng(seed + 55).choice(len(y_aug), k, replace=False)
    return table.iloc[idx].reindex(columns=features).reset_index(drop=True), y_aug[idx]


def _blood_dates(prepared: PreparedData, rows: np.ndarray) -> np.ndarray:
    if "blood_date" not in prepared.table:
        return np.full(len(rows), np.nan)
    return prepared.table["blood_date"].to_numpy(float)[rows]


def train_model(prepared: PreparedData, cfg: dict, nested: bool | None = None,
                progress: Progress = None, source_name: str = "", model_type_name: str | None = None,
                augmentation: PreparedData | None = None) -> dict:
    """Train the full procedure and return a model bundle (a plain dict).

    ``model_type_name`` (e.g. "logistic_regression") overrides cfg["model_type"]; see estimators.py.
    """
    if model_type_name is not None:
        cfg = {**cfg, "model_type": model_type_name}
    kind = model_type(cfg)
    val = cfg["validation"]
    seed = int(val["random_state"])
    nested = bool(val["nested_cv"]) if nested is None else nested
    rows, exclusions, messages = _select_training_rows(prepared, cfg)
    messages = list(prepared.messages) + messages

    y = prepared.labels.to_numpy(float)[rows].astype(int)
    n_pos, n_neg = int(np.sum(y == 1)), int(np.sum(y == 0))
    if min(n_pos, n_neg) < MIN_PER_CLASS:
        raise TrainingError(translate("Too few patients: {pos} LP-positive and {neg} LP-negative in the grey zone "
                                      "(at least {k} of each are required; several hundred are recommended).",
                                      pos=n_pos, neg=n_neg, k=MIN_PER_CLASS))

    table = prepared.table.iloc[rows].reset_index(drop=True)
    candidates = model_feature_names(cfg)
    features = usable_features(table, candidates)
    dropped = [f for f in candidates if f not in features]
    if dropped:
        messages.append(translate("Variables without enough data in the training file (not used by the model): "
                                  "{names}.", names=", ".join(f"{column_name(f)} ({int(table[f].notna().sum())})"
                                                              for f in dropped)))
    sparse = [f"{column_name(f)} ({table[f].isna().mean():.0%})" for f in features if table[f].isna().mean() > 0.4]
    if sparse:
        messages.append(translate("Variables missing in more than 40% of patients: {names}.", names=", ".join(sparse)))
    issues = sum(1 for i in rows if prepared.row_issues[i])
    if issues:
        messages.append(translate("{n} training patient(s) had implausible/invalid values; those values were "
                                  "treated as missing (see the OOF predictions file).", n=issues))
        per_variable = Counter(v for i in rows for v in set(prepared.row_issue_vars[i]))
        messages.append(translate("Values not understood, by variable: {names}.", names=", ".join(
            f"{column_name(v)} ({n})" for v, n in per_variable.most_common())))

    X = table[features]
    folds = _n_folds(y, val["cv_folds"])
    total = folds * int(val["cv_repeats"]) + 1
    if nested:
        total += _n_folds(y, val["outer_folds"])
    counter = _Counter(total, progress)

    aug = _augmentation_data(cfg, features, len(y), seed, augmentation)
    if aug is not None:
        messages.append(translate("Training augmented with {k} literature-based synthetic patients ({file}); "
                                  "thresholds and validation use the {n} real patients only.",
                                  k=len(aug[1]), file=_augmentation_name(cfg, augmentation), n=len(y)))
    synthetic_aug, outside_dated = aug, None
    outside = outside_rows(prepared, cfg, rows)
    if len(outside):
        X_out = prepared.table.iloc[outside][features].reset_index(drop=True)
        y_out = prepared.labels.to_numpy(float)[outside].astype(int)
        outside_dated = (X_out, y_out, _blood_dates(prepared, outside))
        exclusions.update(outside_grey_zone=exclusions["outside_grey_zone"] - len(outside),
                          outside_learning=len(outside), outside_learning_positive=int(y_out.sum()))
        aug = (X_out, y_out) if aug is None else (pd.concat([aug[0], X_out], ignore_index=True), np.r_[aug[1], y_out])
        messages.append(translate("{k} LP patients outside the grey zone were used for learning only; thresholds and "
                                  "validation use the {n} grey-zone patients only.", k=len(outside), n=len(y)))
        if kind in NO_ALL_LP_GAIN:
            messages.append(translate("In simulations, learning from patients outside the grey zone did not improve "
                                      "{model} and can make it worse (Extra Trees clearly). Prefer it for Logistic "
                                      "Regression, Spline Logistic Regression or Gradient Boosting.",
                                      model=model_label(kind)))
    proc = fit_procedure(X, y, cfg, int(val["cv_repeats"]), seed, aug=aug,
                         importance=bool(val.get("permutation_importance", True)), counter=counter)
    oof_scores = proc["oof"]["scores"]
    max_missing = float(cfg["decision"]["max_missing_fraction"])
    oof_decisions = decide(oof_scores, X, proc["thresholds"], max_missing)
    conf = float(cfg["decision"]["confidence_level"])

    auc_model, auc_model_ci = bootstrap_auc_ci(y, oof_scores, seed=seed)
    auc_ptau, auc_ptau_ci = bootstrap_auc_ci(y, X["ptau217"].to_numpy(float), seed=seed)
    fpr, tpr, _ = roc_curve(y, oof_scores)
    fpr_p, tpr_p, _ = roc_curve(y, X["ptau217"].to_numpy(float))

    nested_result = nested_evaluation(X, y, cfg, seed, counter, aug=aug) if nested else None
    temporal = (temporal_evaluation(X, y, _blood_dates(prepared, rows), cfg, seed, synthetic_aug, outside_dated)
                if nested else None)

    for side, key in (("positive", "selection_positive"), ("negative", "selection_negative")):
        if proc["thresholds"][side] is None:
            word = translate("POSITIVE (rule-in)") if side == "positive" else translate("NEGATIVE (rule-out)")
            messages.append(translate("No threshold reached the safety target for {word} calls with the current "
                                      "data: the model will never call a patient {side}. More patients are needed.",
                                      word=word, side=translate(side.upper())))

    if nested_result:
        for side, metric, target in (("positive", "ppv", "target_ppv"), ("negative", "npv", "target_npv")):
            seen = nested_result["metrics"][metric]
            target = float(cfg["decision"][target])
            if proc["thresholds"][side] is not None and seen["n"] and seen["value"] < target:
                messages.append(translate("Caution: in the honest (nested) validation the {metric} was {v:.1%} "
                                          "({n} calls), below the {t:.0%} target, although a threshold was accepted. "
                                          "Confirm it on new patients before relying on {side} calls.",
                                          metric=translate(metric.upper()), v=seen["value"], n=seen["n"], t=target,
                                          side=translate(side.upper())))

    predictions = pd.DataFrame({
        "patient_id": [prepared.ids[i] for i in rows],
        "lp_result": np.where(y == 1, translate("Positive"), translate("Negative")),
        "ptau217": X["ptau217"].to_numpy(),
        "score_oof": np.round(oof_scores, 4),
        "decision_oof": [_decision_word(d) for d in oof_decisions],
        "missing_fraction": np.round(missing_fraction(X), 3),
        "data_issues": ["; ".join(prepared.row_issues[i]) for i in rows],
    })
    if nested_result:
        predictions["score_nested"] = np.round(nested_result["scores"], 4)
        predictions["decision_nested"] = [_decision_word(d) for d in nested_result["decisions"]]

    report = {
        "created": dt.datetime.now().isoformat(timespec="seconds"),
        "model_type": kind,
        "model_label": model_label(kind),
        "source_file": source_name,
        "cohort": {**exclusions, "n_train": int(len(y)), "n_lp_positive": n_pos, "n_lp_negative": n_neg,
                   "prevalence": n_pos / len(y)},
        "features": features,
        "cv": {"folds": proc["oof"]["folds"], "repeats": proc["oof"]["repeats"],
               "repeat_aucs": proc["oof"]["repeat_aucs"]},
        "auc_model": {"value": auc_model, "ci": auc_model_ci},
        "auc_ptau217_alone": {"value": auc_ptau, "ci": auc_ptau_ci},
        "roc": {"model": [fpr.tolist(), tpr.tolist()], "ptau217": [fpr_p.tolist(), tpr_p.tolist()]},
        "thresholds": proc["thresholds"],
        "threshold_details": {
            "positive": proc["selection_positive"]["chosen"],
            "negative": proc["selection_negative"]["chosen"],
        },
        "threshold_curves": {
            "positive": proc["selection_positive"]["candidates"],
            "negative": proc["selection_negative"]["candidates"],
        },
        "oof_triage": triage_metrics(y, oof_decisions, conf),
        "nested": None if nested_result is None else {
            "outer_folds": nested_result["outer_folds"],
            "fold_thresholds": nested_result["fold_thresholds"],
            "metrics": nested_result["metrics"],
        },
        "temporal": temporal,
        "importance": (proc["oof"]["importance"].to_dict(orient="records")
                       if "importance" in proc["oof"] else None),
        "decision_rule": dict(cfg["decision"]),
        "calls_needed_for_bound": minimum_calls_needed(float(cfg["decision"]["target_ppv"]), conf, 5),
        "messages": messages,
    }

    return {
        "format_version": FORMAT_VERSION,
        "model_type": kind,
        "created": report["created"],
        "model": proc["model"],
        "features": features,
        "thresholds": proc["thresholds"],
        "config": config_snapshot(cfg),
        "training_ranges": {f: [float(np.nanmin(X[f])), float(np.nanmax(X[f]))] for f in features},
        "oof_scores": oof_scores,
        "oof_labels": y,
        "background": background_sample(X, seed),              # reference patients for SHAP explanations
        "training_ptau217": X["ptau217"].to_numpy(),            # for the p-tau217-alone decision curve
        "nested_scores": None if nested_result is None else nested_result["scores"],
        "nested_decisions": None if nested_result is None else nested_result["decisions"],
        "predictions": predictions,
        "report": report,
        "versions": {"python": platform.python_version(), "scikit-learn": sklearn.__version__,
                     "numpy": np.__version__, "pandas": pd.__version__},
    }


def _decision_word(code: int) -> str:
    return {1: translate("POSITIVE"), 0: translate("NEGATIVE")}.get(int(code), translate("INCONCLUSIVE"))


def save_bundle(bundle: dict, out_dir: str | Path) -> Path:
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / "model.joblib"
    joblib.dump(bundle, path, compress=3)
    info = {"model_type": bundle.get("model_type", DEFAULT_TYPE), "created": bundle["created"],
            "source_file": bundle["report"].get("source_file"), "n_train": bundle["report"]["cohort"]["n_train"]}
    (out_dir / "model_info.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    return path


def model_info(folder: str | Path) -> dict:
    """Small description of a saved model without loading it (model_info.json; older folders: Random Forest)."""
    path = Path(folder) / "model_info.json"
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            pass
    return {"model_type": DEFAULT_TYPE}


def load_bundle(path: str | Path) -> dict:
    """Load a model saved by :func:`save_bundle`.

    Security note: joblib/pickle files can execute code when loaded. Only load
    model files that you created yourself.
    """
    path = Path(path)
    if path.is_dir():
        path = path / "model.joblib"
    bundle = joblib.load(path)
    if not isinstance(bundle, dict) or bundle.get("format_version") != FORMAT_VERSION:
        raise TrainingError(translate("{path} is not a model file produced by this project (or an old version).",
                                      path=path))
    bundle.setdefault("model_type", DEFAULT_TYPE)          # models saved before other algorithms existed
    bundle["report"].setdefault("model_type", bundle["model_type"])
    bundle["report"].setdefault("model_label", model_label(bundle["model_type"]))
    return bundle
