# Analysis plan (draft, written before seeing the real data)

**Status:** draft of 28 December 2026. It becomes final when the points marked **[TBC]** (to be confirmed by the centre)
and the choices in section 11 are filled in. Finalise it **before any model is trained on the real data**. Reading the
data check (counts, missing values, unrecognised columns) before that is allowed.

## 1. Question

In memory-clinic patients whose plasma p-tau217 is in the grey zone (0.14-0.43 pg/mL), can p-tau217 combined with
routine clinical and blood data predict the lumbar-puncture (LP) result well enough to avoid part of the LPs?

## 2. Patients

- **Design:** retrospective cohort from one centre. Period: **[TBC]**. Number with an LP: **[TBC]**.
- **Included:** plasma p-tau217 from 0.14 to 0.43 pg/mL (Lumipulse), and an LP result.
- **Excluded:** atypical features (red flag), no usable LP result, no p-tau217 value.
- **Repeated visits:** one per patient: the blood test closest to the LP if the dates or the days between are known,
  otherwise the first usable row of the file.
- The number excluded for each reason is reported.

## 3. Outcome to predict

The LP result as recorded by the centre: positive or negative.

- Meaning of "positive" (amyloid only, A+, or amyloid and tau, A+T+), assay and cut-offs: **[TBC]**.
- Did any of these change during the period? **[TBC]**
- How were borderline results recorded? **[TBC]**
- Results such as "borderline" or "A+T-" that are neither positive nor negative under that definition are left out and
  counted. If there are any, the conclusions apply only to patients with a clear LP result.

**Limitation if only positive/negative is available:** wrong or borderline LP results cannot be identified. In the
simulations they mainly reduced the number of LPs avoided ([SMALL_COHORTS.md](SMALL_COHORTS.md)).

## 4. Variables of the model

Ten, all available before the LP and fixed now: p-tau217, clinical stage (SCD / MCI / dementia), APOE e4 alleles, eGFR,
anaemia, triglycerides, BMI, hypertension, previous stroke, sleep apnoea.

- LP values, dates and the days between blood test and LP are never model variables.
- A variable with almost no values in the file (fewer than 10 values, or under 5 % of patients) is dropped
  automatically and reported. No variable is added or removed because of the results.

## 5. Main analysis

- **Model:** Logistic Regression, with the settings now in `config.yaml`. The other seven, including Random Forest, are
  secondary (section 7). In the app, choose it at the top right before training: Random Forest is preselected.
- **Missing values:** replaced by the median of the training patients, with an indicator that the value was missing.
  Patients missing more than half of the variables are INCONCLUSIVE.
- **Decision rule:** POSITIVE only if PPV >= 90 %, and NEGATIVE only if NPV >= 90 %, each shown with 95 % confidence
  (one-sided Clopper-Pearson bound, at least 10 patients per side). Everyone else is INCONCLUSIVE and has the LP.
- **Validation:** thresholds from 5-fold cross-validation repeated 5 times; performance from nested cross-validation
  (5 outer folds), where each patient is classified by a model that never saw that patient. Random seed 42.

## 6. Main result and how it will be read

**Main result:** percentage of grey-zone patients classified POSITIVE or NEGATIVE (LPs avoided) in the nested validation,
with its 95 % confidence interval, together with the PPV and NPV of those calls and theirs.

POSITIVE and NEGATIVE are judged separately:

| Threshold passes the 90 % / 95 % rule | PPV or NPV in the nested validation | Conclusion |
|---|---|---|
| yes | 90 % or more | supported in this cohort; needs confirmation in new patients |
| yes | below 90 %, or no calls | not confirmed |
| no | - | not shown with this number of patients |

"Not shown" is a valid result and will be reported. The 90 % target, the confidence level and the grey zone will not be
changed to obtain a positive result.

## 7. Secondary analyses

They describe and compare; none replaces the main result, even if it looks better.

1. The other seven models on the same patients, with paired differences from Logistic Regression.
2. p-tau217 alone (Logistic Regression), to see what the other variables add
   (`train.py --config` with a copy of `config.yaml` in which only `ptau217` has `use_as_feature: true`).
3. AUC, calibration (Brier score), decision curves, and variable importance (SHAP).
4. Also learning from LP patients outside the grey zone, if the centre provides them.

**Only if the centre has the information (all optional):**

5. Without patients with more than 180 days between blood test and LP. Needs both dates **or** the number of days.
6. Training on the earlier patients and testing on the most recent 25 %. Needs the blood-test date.
7. Without borderline LP results. Needs the CSF values and the laboratory's cut-offs.

An analysis that cannot be done is reported as "not possible", with the reason.

## 8. Number of patients

There is no fixed minimum; the number available decides what can be shown. For **each side**, the rule needs at least
29 calls with no error, 46 with one, 61 with two, 76 with three. If the calls are truly correct:

| True PPV or NPV | Calls needed on that side for about 80 % chance of passing |
|---|---|
| 98 % | 61 |
| 97 % | 89 |
| 95 % | 203 |
| 93 % | 593 |

These are patients **classified on that side**, not all grey-zone patients, and are approximate (one fixed threshold).
With fewer than about 30 patients in either LP group, the analysis is called exploratory.

## 9. Known limitations

- One centre, retrospective, and only patients who had an LP: they may differ from those who did not.
- PPV and NPV depend on how common a positive LP is. They cannot be carried over to a clinic where that differs.
- Choosing a threshold on the same data is slightly optimistic: in simulations, about 4-7 % of accepted thresholds were
  truly below 90 %. The nested validation is reported for this reason.
- The variables and settings were chosen on synthetic data.
- Clinical use would need confirmation in new patients, and ethical and regulatory approval.

## 10. Data protection and reporting

- Ethics approval and data agreement: **[TBC]**.
- Pseudonymised IDs only. Data and trained models stay on the local computer, never on GitHub. If dates cannot be shared,
  the number of days is enough for analysis 5.
- Reported following TRIPOD+AI, with the version of the program (git commit) that was used.

## 11. To fill in before training

| Point | Needed? | Answer |
|---|---|---|
| Meaning of "positive" (A+ or A+T+) | **yes** | |
| Assay or cut-off changes during the period | **yes** | |
| How borderline results were recorded | **yes** | |
| Period, and number of grey-zone patients with an LP | **yes** | |
| Ethics approval / data agreement | **yes** | |
| Main model | **yes** | Logistic Regression (decided by the author on 28 December 2026, before any real data) |
| Patients with LP outside the grey zone | optional | |
| Dates of blood test and LP, or days between | optional | |
| CSF values and cut-offs | optional | |

**Final version:** date ________  git commit ________  approved by ________

## 12. Changes after the final version

| Date | Change | Reason | Before or after seeing results? |
|---|---|---|---|
| | | | |
