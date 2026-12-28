"""Data check of a file BEFORE training: what was understood, what was not, and who would be used.

Nothing is trained and nothing is changed. The result is a set of small tables shown in the app
("Train model" tab) and by  python check_data.py my_cohort.xlsx [--excel report.xlsx].
"""

from __future__ import annotations

import io
from collections import Counter

import numpy as np
import pandas as pd

from .config import feature_specs, model_feature_names, normalize_name
from .data import PreparedData, patient_key
from .i18n import column_name, tr
from .lp_check import active_cutoffs, days_disagree, lp_quality
from .model import MIN_PER_CLASS, TrainingError, _select_training_rows, outside_rows, usable_features

SUSPECT_FRACTION = 0.2         # this share of impossible values in a column suggests a wrong unit or coding


PERSONAL_DATA = {normalize_name(x) for x in (
    "nome", "name", "patient name", "nome do doente", "nome doente", "nome completo", "apelido", "surname",
    "processo", "n processo", "nº processo", "numero processo", "processo clinico", "nif", "nus", "sns", "n sns",
    "nº sns", "numero sns", "utente", "numero utente", "nº utente", "data nascimento", "data de nascimento",
    "date of birth", "birth date", "dob", "morada", "address", "telefone", "telemovel", "phone", "email", "e-mail")}


def check_data(prepared: PreparedData, cfg: dict) -> dict:
    """{"patients": frame, "columns": frame, "repeated": frame, "problems": [texts], "notes": [texts], "n_train": int}"""
    try:
        rows, excluded, _ = _select_training_rows(prepared, cfg)
        labels = prepared.labels.to_numpy(float)[rows]
        n_pos, n_neg = int((labels == 1).sum()), int((labels == 0).sum())
        n_outside = len(outside_rows(prepared, cfg, rows))
    except TrainingError:                                       # no LP column: only the columns can be checked
        rows, excluded, n_pos, n_neg = np.arange(0), None, 0, 0

    problems: list[str] = []
    columns = _columns_table(prepared, cfg, rows, problems)
    if excluded is None:
        problems.insert(0, tr("No lumbar-puncture result column was found: this file cannot be used for training."))
        patients = pd.DataFrame({tr("Patients"): [tr("Rows in the file")], "n": [prepared.n]})
    else:
        if min(n_pos, n_neg) < MIN_PER_CLASS:
            problems.insert(0, tr("Too few patients for training: {pos} LP-positive and {neg} LP-negative.",
                                  pos=n_pos, neg=n_neg))
        patients = pd.DataFrame([
            (tr("Rows in the file"), excluded["rows_in_file"]),
            (tr("Excluded: no usable LP result"), excluded["missing_lp_result"]),
            (tr("Excluded: no p-tau217 value"), excluded["missing_ptau217"]),
            (tr("Excluded: outside the grey zone"), excluded["outside_grey_zone"] - n_outside),
            (tr("Excluded: red flag"), excluded["red_flag"]),
            (tr("Excluded: doubtful LP result or dates too far apart"), excluded["lp_quality_excluded"]),
            (tr("Excluded: repeated row of the same patient"), excluded["repeated_patients"]),
            (tr("Patients used for training"), len(rows)),
            (tr("   of which LP-positive"), n_pos),
            (tr("   of which LP-negative"), n_neg),
            *([(tr("Used for learning only (outside the grey zone)"), n_outside)] if n_outside else []),
        ], columns=[tr("Patients"), "n"])

    personal = [str(c) for c in prepared.raw.columns if normalize_name(c) in PERSONAL_DATA]
    if personal:
        problems.append(tr("These columns look like personal data: {names}. Delete them and use a study code as "
                           "patient_id: identifiers are stored inside the trained model.", names=", ".join(personal)))
    without_id = sum(str(pid).startswith("row_") for pid in prepared.ids)
    if without_id:
        problems.append(tr("{n} row(s) have no patient identifier: repeated visits of the same patient cannot be "
                           "detected there.", n=without_id))
    repeated = _repeated_table(prepared)
    if len(repeated):
        problems.append(tr("{n} patient(s) appear on more than one row. Only one row of each is used: the blood test "
                           "closest to the lumbar puncture if both dates are given, otherwise the first usable row.",
                           n=len(repeated)))
        disagree = int(repeated[tr("Different LP results")].eq(tr("yes")).sum())
        if disagree:
            problems.append(tr("{n} of the repeated patients have different lumbar-puncture results on different "
                               "rows: check them.", n=disagree))
    checks = _lp_table(prepared, cfg, problems)
    return {"patients": patients, "columns": columns, "repeated": repeated, "lp_checks": checks, "problems": problems,
            "notes": list(prepared.messages), "n_train": len(rows)}


def _columns_table(prepared: PreparedData, cfg: dict, rows: np.ndarray, problems: list[str]) -> pd.DataFrame:
    wanted = model_feature_names(cfg)
    subset = prepared.table.iloc[rows].reset_index(drop=True) if len(rows) else prepared.table
    enough = usable_features(subset, wanted)
    # inputs of computed variables, red flags and LP checks matter too; other unused columns are only listed
    matters = {*wanted, "age", "sex", "creatinine", "hemoglobin", *(cfg["decision"].get("red_flags") or []),
               *(spec.name for spec in feature_specs(cfg) if spec.type == "date" or spec.training_only)}
    out = []
    for spec in feature_specs(cfg):
        header = prepared.columns_found.get(spec.name)
        if header is None and spec.name not in wanted:
            continue
        name = column_name(spec.name)
        bad = Counter(prepared.bad_values.get(spec.name, []))
        n_bad = sum(bad.values())
        n_filled = int(subset[spec.name].notna().sum())
        if spec.name not in wanted:
            use = tr("only to check the LP result") if spec.training_only or spec.type == "date" else tr(
                "not a model variable")
        elif spec.name in enough:
            use = tr("used")
        else:
            use = tr("NOT used: too few values")
            problems.append(tr("'{name}' has too few values ({n}) and would not be used by the model.", name=name,
                               n=n_filled))
        given = n_bad + int(prepared.table[spec.name].notna().sum())
        if spec.name in matters and n_bad and n_bad >= SUSPECT_FRACTION * given:
            problems.append(tr("'{name}': {n} of {total} values are impossible or not understood (e.g. {examples}). "
                               "Check the unit (expected: {unit}) or the coding.", name=name, n=n_bad, total=given,
                               examples=", ".join(list(bad)[:3]), unit=spec.unit or "-"))
        out.append({
            tr("Variable"): name,
            tr("Column in the file"): header or (tr("(computed)") if spec.compute and n_filled else tr("(absent)")),
            tr("In the model"): use,
            tr("Patients with a value"): n_filled,
            tr("Missing"): f"{1 - n_filled / max(len(subset), 1):.0%}",
            tr("Median"): f"{subset[spec.name].median():.3g}" if n_filled and spec.type == "numeric" else "",
            tr("Not understood"): n_bad,
            tr("Examples"): ", ".join(f"{value} (x{count})" for value, count in bad.most_common(5)),
        })
    return pd.DataFrame(out)


def _lp_table(prepared: PreparedData, cfg: dict, problems: list[str]) -> pd.DataFrame:
    """The rows whose LP result or dates need a look (see lp_check.py)."""
    names = {"contradictory": tr("CSF values contradict the LP result"), "borderline": tr("borderline CSF value"),
             "interval": tr("blood test and LP too far apart")}
    heads = [tr("Patient"), tr("LP result"), tr("Result from the CSF values"), tr("Days from blood test to LP"),
             tr("To check"), tr("Excluded")]
    if prepared.labels is None:
        return pd.DataFrame(columns=heads)
    section = cfg.get("lp_check") or {}
    has_csf = any(c.startswith("csf_") for c in prepared.columns_found)
    if has_csf and not active_cutoffs(cfg):
        problems.append(tr("The file has CSF values, but they were not checked: enter the cut-offs of your laboratory "
                           "(app: 'LP result and date checks'; config.yaml: lp_check)."))
    n = int(days_disagree(prepared.table).sum())
    if n:
        problems.append(tr("{n} row(s): the number of days between blood test and LP does not match the two dates "
                           "(the dates are used).", n=n))
    quality = lp_quality(prepared, cfg)
    word = {1.0: tr("Positive"), 0.0: tr("Negative")}
    out = []
    for i in np.flatnonzero(quality[list(names)].any(axis=1)):
        row = quality.iloc[i]
        out.append(dict(zip(heads, (
            prepared.ids[i], word.get(prepared.labels[i], ""),
            tr("borderline") if row["borderline"] else word.get(row["csf_result"], ""),
            "" if np.isnan(row["days"]) else str(int(row["days"])),
            "; ".join(text for key, text in names.items() if row[key]),
            tr("yes") if row["excluded"] else tr("no")))))
    for key, text in names.items():
        n = int(quality[key].sum())
        if n:
            problems.append(tr("{n} row(s): {what} ({action}).", n=n, what=text, action=tr("excluded")
                               if section.get(key, "flag") == "exclude" else tr("kept, please check")))
    if active_cutoffs(cfg):
        n = int((~quality["csf_result"].isna() & prepared.labels.isna()).sum())
        if n:
            problems.append(tr("{n} row(s) have CSF values but no LP result: they are not used until the result is "
                               "written in the file.", n=n))
    return pd.DataFrame(out, columns=heads)


def _repeated_table(prepared: PreparedData) -> pd.DataFrame:
    groups: dict[str, list[int]] = {}
    for i, pid in enumerate(prepared.ids):
        groups.setdefault(patient_key(pid), []).append(i)
    out = []
    for index in groups.values():
        if len(index) < 2:
            continue
        results = set() if prepared.labels is None else set(prepared.labels.iloc[index].dropna())
        out.append({tr("Patient"): prepared.ids[index[0]], tr("Rows"): len(index),
                    tr("Different LP results"): tr("yes") if len(results) > 1 else tr("no")})
    return pd.DataFrame(out, columns=[tr("Patient"), tr("Rows"), tr("Different LP results")])


def data_check_excel(result: dict) -> bytes:
    buffer = io.BytesIO()
    with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
        texts = [(tr("Problem"), t) for t in result["problems"]] + [(tr("Note"), t) for t in result["notes"]]
        for name, frame in ((tr("Patients"), result["patients"]), (tr("Columns"), result["columns"]),
                            (tr("Repeated patients"), result["repeated"]), (tr("LP checks"), result["lp_checks"]),
                            (tr("Problems"), pd.DataFrame(texts, columns=[tr("Type"), tr("Text")]))):
            frame.to_excel(writer, sheet_name=name, index=False)
            sheet = writer.sheets[name]
            for cells in sheet.columns:
                width = max(len(str(c.value or "")) for c in cells)
                sheet.column_dimensions[cells[0].column_letter].width = min(max(width + 2, 10), 90)
    return buffer.getvalue()
