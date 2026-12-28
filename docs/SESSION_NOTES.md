# Session notes - state of the project and decisions (for continuing the work)

Last updated 2026-12-28. Branch `claude/alzheimer-rf-prediction-pzvrf5` (GitHub redspawner/Random_Forest_Project).
All work is committed and pushed. Detailed explanations: `README.md`, `docs/PROJECT_GUIDE.md`,
`docs/VARIABLE_ANALYSIS.md`, `data/default_training/DATASET_CARD.md`.

## Goal (from the user)
A Random Forest for memory-clinic patients whose Lumipulse plasma p-tau217 is in the grey zone
**0.14–0.43 pg/mL**. The label is the lumbar-puncture (CSF) result. Each patient gets POSITIVE / NEGATIVE
when the confidence target is met; otherwise INCONCLUSIVE → lumbar puncture. The aim is fewer LPs. There is
a drag-and-drop app (Excel in, Excel out). This is a proof of concept for a class, and possibly a thesis
later with a Coimbra cohort. Answer in English. The user's own guidelines override the Gemini chat.

## Current decisions (all user-confirmed)
- **Safety rule:** PPV ≥ **90 %** and NPV ≥ **90 %**, each proven by a one-sided 95 % Clopper–Pearson
  lower bound on out-of-fold scores (`config.yaml → decision`). It started at 95 %/95 %. The user
  switched to 90 %/90 % because 95 % certified nothing with realistic data and 600 patients.
- **Model variables (10, "compact 10"):** ptau217, clinical_stage (SCD/MCI/Dementia), ab42_ab40_ratio,
  ptau217_ab42_ratio, apoe4, stroke, egfr, triglycerides, hypertension (known/medicated), anemia (WHO, from
  haemoglobin+sex).
- **Template inputs (15 columns):** patient_id, age, sex, egfr, creatinine, triglycerides, hemoglobin,
  ptau217, ab42, ab40, ab42_ab40_ratio, apoe4, hypertension, stroke, clinical_stage, atypical_features
  (red flag), plus lp_result for training.
- **Removed on request:** p-tau181 and GFAP (forced; not measured in the future cohort). NfL, heart rate,
  blood pressures, glucose, Fazekas, MoCA, MTA, BMI, LDL/HDL, diabetes, heart disease, sleep apnoea, weight
  loss and education were removed after the variable analyses and the user's one-by-one choices.
- **Aβ42/Aβ40:** treated as always measured (part of the work-up). **APOE:** usually available.
  **MRI rating availability:** uncertain, so dropped.
- **Red flag:** `atypical_features` = yes → never classified (INCONCLUSIVE). Source: the Italian 2026
  position paper.
- **Default (shipped) model:** `models/default/` (committed) with `manifest.json` (SHA-256 of the dataset).
  Trained on `data/default_training/synthetic_training_dataset.xlsx` (600 grey-zone patients; the user
  rejected 2,500 as unrealistic). `train.py --default` retrains it. The app retrains it automatically if
  it is missing or incompatible.

## Update 2026-12-28: ready for a real hospital file (Coimbra data expected end of January)
- **Reading:** Portuguese labels, A+T+/A-T-, "+/-", APOE without slash or turned into a date, stage descriptions, H/M sex,
  `>60` eGFR, Windows CSV, title rows, other sheets, conflicting p-tau217 columns refused. `diagnosis` is no longer an
  alias of the LP result. Problems in columns the model does not use no longer block a patient.
- **Training:** one row per patient; red-flag patients left out (never classified in use); patients missing > 50 % do
  not count for the thresholds; variables with fewer than 10 values or 5 % are dropped. Shipped models retrained (578
  patients, same conclusions). A warning appears when the nested PPV/NPV is below target.
- **Data check** before training: `greyzone_rf/datacheck.py`, Train tab, `check_data.py`.
- **Privacy:** the GitHub repository is PUBLIC. `.gitignore` blocks all spreadsheets and models except listed public
  files; `train.py --default` refuses non-synthetic data into `models/default*`.
- **Tests:** `tests/test_hospital_file.py`. Stress tests of the safety rule: end of `docs/MODEL_COMPARISON.md`
  (valid for a similar patient mix, not when prevalence changes).
- **All-LP training (added, off by default):** patients outside the grey zone are used for learning only
  (`train_only_on_grey_zone: false`, `train.py --all-lp`, checkbox in the app). Helps LR, Spline LR, GB and XGBoost with
  about 100 grey-zone patients; harms Extra Trees. Before this, `false` wrongly put those patients in the 90 % proof.
- **LP result and date checks (added):** `greyzone_rf/lp_check.py`, `config.yaml → lp_check`, expander in the Train tab.
  Optional training-only columns csf_*, blood_date, lp_date, days_blood_to_lp (never model variables). Flags contradictory, borderline and
  > 180 days; each can be excluded. CSF cut-offs are null until Coimbra gives them. Closest blood test for repeat
  visits; test on the most recent 25 % when dates exist.
- **Analysis plan:** `docs/ANALYSIS_PLAN.md` (draft). Main model = Logistic Regression, decided by the user on
  2026-12-28. The app preselects it (`config.yaml ->
  preselected_model`); `train.py` without `--model` still trains Random Forest. Coimbra's answers are expected later in January.
- **Label noise:** 5 % wrong LP results cut the LPs avoided from 67 % to 8 % in simulation (`docs/SMALL_COHORTS.md`).

## Update 2026-11-20 (third round): extra factors, SMOTE, training-set library
- **Generator version 3** = v2 + TSH / thyroid disease, sleep apnoea, MRI MTA / Fazekas (about half missing),
  MMSE, triglyceride and hyperfiltration effects (separate random stream; v2 is unchanged). It is the new
  default dataset.
- **Model variables: 10** (base 8 + BMI + sleep apnoea, the only consistent small gain). Thyroid, MMSE and MRI
  are in the template but `use_as_feature: false` (no measurable gain in the simulation; test on real data).
- **SMOTE / random oversampling / noise:** `greyzone_rf/resampling.py`, training-only, OFF. No AUC gain; worse
  calibration.
- **XGBoost monotone constraints:** on (same accuracy, plausible directions).
- **`make_training_sets.py`:** v3 at 150-5000 patients, weak/strong-effect scenarios, v2, v1
  (`data/synthetic/training_sets/`).
- Results: `docs/EXTRA_FACTORS.md`. Strict 90/90 + 95 % still certifies nothing with 600 patients.

## Update 2026-11-20 (second round): realistic data, no Aβ, SHAP, DCA, XGBoost
- **Aβ42/Aβ40 are switched off** (not measured in Coimbra). `use_as_feature: false` and `in_template: false`
  for ab42, ab40 and both ratios. The models use 8 variables; the template has 13 columns.
- **New default dataset: generator v2** (`greyzone_rf/synthetic_v2.py`):
  - real CHS covariates;
  - real Knight ADRC CSF data (APOE × clinical status amyloid odds ratios, `data/external/`);
  - non-linear biology: kidney hinge, sigmoid p-tau217 vs amyloid load, APOE dose × age, stage mix.
  - Calibration in `DATASET_CARD.md`: p-tau217 AUC 0.953, grey zone 34 %, NPV < 0.14 = 0.94, PPV > 0.43 =
    0.98, anaemia ratio 1.39.
  - v1 stays available with `version=1`.
- **The user chose to keep strict 90/90 + 95 % on the realistic data.** Result: no model certifies any
  threshold with 600 patients (grey-zone AUC ceiling about 0.80 with these variables), so every grey-zone
  patient is INCONCLUSIVE.
  - About 10,000 patients would be needed (≈ 36 % of LPs avoided with XGBoost at n = 10,000).
  - With Aβ kept, v2 reaches AUC about 0.83, still with very few certified calls.
  - The app sidebar warns when no threshold is certified.
- **New models:** XGBoost (`xgboost-cpu`) and Spline Logistic Regression (GAM-like). Eight types are in the
  switch. Settings sweep: CV AUC 0.78–0.81 for every setting; the data, not the model, limit performance.
- **SHAP** (`greyzone_rf/explain.py`, `shap` 0.54):
  - exact Shapley values of the score versus 100 background training patients, stored in the bundle;
  - shown as a collapsed per-patient section (waterfall + table + all-patients Excel) and a global summary in
    the model report.
- **Decision curve analysis** in Compare models (`compare.decision_curves`): net benefit and net LPs avoided
  per 100 patients, with an explanation text.
- **Small cohorts:** training-only augmentation (`config.yaml → augmentation`). It never counts for the
  thresholds. See `docs/SMALL_COHORTS.md`: a matched literature prior lets 100 real patients reach AUC 0.79
  instead of 0.74; a mismatched prior hurts from 300 patients on.
- Fixed: `data/external/` was git-ignored. It is now tracked (needed to regenerate the data and for the tests).

## Model types (added 2026-11-20)
- **Switch at the top right** of the app: Random Forest (default, unchanged), Logistic Regression,
  Gradient Boosting (HistGB), Extra Trees, SVM (Platt) and Ensemble (RF+LR+GB).
  - `greyzone_rf/estimators.py`; settings in `config.yaml → models:`; `model_types:` lists what the
    switch offers.
  - Same procedure, the same 90/90 rule with 95 % confidence, and the same safeguards for every
    model (`tests/test_models.py`).
- **Shipped models:** `models/default` (RF) and `models/default_<type>`. Each folder has
  `model_info.json`; bundles store `model_type`, `nested_scores` and `nested_decisions`. Older
  bundles load as RF.
- **Compare models tab** (`greyzone_rf/compare.py`): table, paired bootstrap differences, ROC /
  LPs-avoided / calibration figures, and every model on one file.
- **Results (synthetic):**
  - LR is best: nested 59 % of LPs avoided vs RF 38 % (19 vs 17 wrong calls);
  - GB makes the fewest errors;
  - all six meet PPV/NPV ≥ 90 % on 6,000 independent synthetic patients;
  - the generator is log-linear, so it favours LR; redo the ranking on real data.
- Full detail: `docs/MODEL_COMPARISON.md`; reproduce with `tools/benchmark_models.py`.
- **Output column changes:** `AI RF score` → `AI score`, plus `AI model`. The results key
  `rf_score` → `score`.

## Data
- **Hybrid synthetic dataset:**
  - real clinical covariates from the **Cardiovascular Health Study MRI sub-study** (n = 735; rigr /
    CardioDataSets via Rdatasets, vendored in `data/external/`);
  - APOE frequencies from the **Knight ADRC** CSF study;
  - simulated amyloid/LP label and biomarkers, calibrated to published values (p-tau217 AUC 0.95, ratio
    0.97, Aβ42/40 0.72–0.85, +12 % p-tau217 per 10 mL/min lower eGFR, anaemia cut-off ratio 1.40, etc.).
- **Literature inputs** included a user-supplied VeraHealth summary. Its DOIs were not opened (network
  blocks nature.com, springer, PMC and python.org; only GitHub raw, PyPI and NuGet are reachable).
- **Examples:** `examples/` holds the training file, the new-patient file and the output. There is also
  a **test sample** `test_sample_56_patients.xlsx` with an answer key: 50 grey-zone patients plus 6
  special cases. Expected result: 7 POS / 18 NEG / 28 INC / 2 N/A / 1 CHECK DATA.

## Key results (synthetic, default model)
- AUC 0.887 (p-tau217 alone 0.753). Thresholds: POSITIVE ≥ 0.76, NEGATIVE ≤ 0.18.
- **Nested CV:** 38 % of LPs avoided, 17/600 wrong calls (mostly false negatives).
- **6,000 independent synthetic patients:** 53 % avoided, PPV 92.8 % (CI 91.1–94.3), NPV 95.6 %.
- **Why the earlier build looked better:**
  - removing p-tau181/GFAP: LPs avoided 37 % → 16 %;
  - real CHS covariates (older, worse kidney function, more vascular disease, lower grey-zone
    prevalence): 37 % → 16 %;
  - both together: 3 %.
- **Sample size:**
  - fewer than about 300 grey-zone patients gives unstable results; at n = 75 one run had a true NPV
    of 0.84;
  - at 95 %/95 % the realistic model needed 1,500–2,500 patients for rule-out only.
- **Publication view:**
  - feasible if the Coimbra grey zone has ≥ 300–500 patients with LP **and** temporal or external
    validation;
  - must compare against the p-tau217/Aβ42 ratio with two cut-offs and logistic regression;
  - follow TRIPOD+AI;
  - with about 100–150 grey-zone patients → a feasibility/pilot paper.

## Code map
`greyzone_rf/`:
- `config` – config loading; feature types numeric / sex / apoe4 / binary / stage.
- `data` – parsing, plausibility checks, CKD-EPI 2021, anaemia_who, ratios.
- `stats` – Clopper–Pearson and threshold selection.
- `model` – repeated CV, nested CV, joblib parallel.
- `predict` – red flags, missing > 50 % → INC, "your file with predictions added" (AI columns).
- `report`, `template`.
- `synthetic` – generator; `real=True` uses CHS.
- `ablation` – leave-one-out and forward selection.
- `default_model`.

CLIs: `train.py` (`--default`), `predict.py`, `analyze_variables.py`, `make_demo_data.py`
(`--overwrite-default`), `run_app.py` (waits for health, uses 127.0.0.1, free port fallback).

App: `app.py` (Streamlit). There are 27 pytest tests.

## Windows
- **Normal install:** `install.bat` → `run_app.bat`.
- **Portable bundle (works for the user):**
  - built by `tools/build_portable.py`: NuGet Python 3.13.17 + win_amd64 wheels of
    `requirements-pinned.txt`;
  - `START_APP.bat`; zip of about 162 MB;
  - not in git (`dist/` is ignored; over the 100 MB limit). It is built and tested on every push by
    `.github/workflows/portable-windows.yml`; download it from Actions → Artifacts (kept 30 days).
    A GitHub Release is suggested for a permanent link.
- **Open issue last seen:** "Port 8501 is not available" came from the user running the OLD bundle while
  another copy was still open. The new launcher picks the next port. The user should end old python.exe
  processes and use the latest zip.
- **Portuguese version (pt-PT):**
  - `config.yaml → language: pt` (or `GREYZONE_LANG=pt`). Texts are in `greyzone_rf/i18n_pt.py`;
    `tests/test_i18n.py` checks that every text has a translation;
  - the portable bundle is `tools/build_portable.py --lang pt` → `TriagemZonaCinzenta_portatil_win64.zip`
    with `INICIAR_APLICACAO.bat`. CI builds and tests both languages;
  - the long documentation (README, guide) stays in English.
- The GitHub account billing lock was resolved by the user adding a card. The $0 budgets can stay.
