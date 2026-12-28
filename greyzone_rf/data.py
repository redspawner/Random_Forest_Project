"""Reading, validating and cleaning patient files (Excel or CSV).

The functions here never silently change a value. Every correction (unit
brackets ignored, comma decimals, censored values, computed eGFR, ...) is
recorded as a note, and every implausible value is recorded as an issue.
"""

from __future__ import annotations

import datetime as dt
import io
import math
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, BinaryIO

import numpy as np
import pandas as pd

from .config import FeatureSpec, feature_specs, normalize_name
from .i18n import column_name, pt_aliases, tr

MISSING_TOKENS = {"", "na", "n/a", "nan", "none", "null", "-", "--", "nd", "missing", "?", "nr"}
SEX_VALUES = {
    "f": 1, "female": 1, "feminino": 1, "fem": 1, "mulher": 1, "woman": 1,
    "m": 0, "male": 0, "masculino": 0, "masc": 0, "homem": 0, "man": 0,
}
BINARY_VALUES = {
    "1": 1, "yes": 1, "y": 1, "sim": 1, "s": 1, "true": 1, "positive": 1, "positivo": 1,
    "0": 0, "no": 0, "n": 0, "nao": 0, "false": 0, "negative": 0, "negativo": 0,
    "positiva": 1, "presente": 1, "present": 1, "negativa": 0, "ausente": 0, "absent": 0,
}
# A+T- is deliberately NOT here: it is positive for "amyloid only" and not for "amyloid plus tau", so the
# file must say Positive or Negative according to the definition chosen for the study.
LABEL_VALUES = {
    "positiva": 1, "a+t+": 1, "da": 1, "negativa": 0, "a-t-": 0, "a-t+": 0, "naoda": 0, "nao-da": 0,
    "positive": 1, "pos": 1, "positivo": 1, "1": 1, "yes": 1, "sim": 1, "+": 1,
    "ad+": 1, "a+": 1, "amyloid+": 1, "ad": 1, "true": 1,
    "negative": 0, "neg": 0, "negativo": 0, "0": 0, "no": 0, "nao": 0,
    "ad-": 0, "a-": 0, "amyloid-": 0, "nonad": 0, "non-ad": 0, "false": 0,
}
APOE_GENOTYPE = re.compile(r"^e?([234])[/\-_.,;|]?e?([234])$")      # E3/E4, E3E4, e3-e4, 3/4, 34


class DataError(ValueError):
    """Raised when a file cannot be used at all (e.g. no p-tau217 column)."""


@dataclass
class PreparedData:
    """A patient table after parsing and checking."""

    ids: list[str]
    table: pd.DataFrame                 # one numeric column per variable (NaN = missing)
    labels: pd.Series | None            # 1 = LP positive, 0 = LP negative, NaN = unknown
    raw: pd.DataFrame                   # the file as read (empty rows removed)
    row_issues: list[list[str]]         # blocking problems (implausible / invalid values)
    row_notes: list[list[str]]          # non-blocking remarks
    # variable of each entry of row_issues (same shape), so that a problem in a column the model does not
    # use need not block the patient; and the original cell text, for the data check
    row_issue_vars: list[list[str]] = field(default_factory=list)
    bad_values: dict[str, list[str]] = field(default_factory=dict)
    messages: list[str] = field(default_factory=list)          # file-level warnings
    columns_found: dict[str, str] = field(default_factory=dict)  # variable -> header in file
    unrecognized_columns: list[str] = field(default_factory=list)
    source: dict | None = None        # original file (bytes, sheet, row numbers) when read from disk/upload

    @property
    def n(self) -> int:
        return len(self.ids)


# ---------------------------------------------------------------------------
# File reading
# ---------------------------------------------------------------------------
def _decode_csv(content: bytes) -> str:
    """UTF-8 when valid; otherwise the Windows encoding that Excel uses for "CSV" in Portugal."""
    if content[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return content.decode("utf-16")
    try:
        return content.decode("utf-8-sig")
    except UnicodeDecodeError:
        return content.decode("cp1252", errors="replace")


HEADER_NAMES = frozenset({"ptau217", "plasmaptau217"})       # how the table header is recognised in a file
HEADER_SEARCH_ROWS = 25


def _header_row(rows, names) -> int | None:
    """Position of the header in the first rows of a sheet (titles or notes may come before it)."""
    for i, row in enumerate(rows):
        cells = [c for c in row if c is not None and str(c).strip() not in ("", "nan")]
        if len(cells) >= 2 and any(normalize_name(c) in names for c in cells):
            return i
    return None


def _read_excel(content: bytes, names) -> tuple[pd.DataFrame, str, int]:
    """(table, sheet, header position). The sheet "Patients" is preferred, then the first with a p-tau217 column."""
    workbook = pd.ExcelFile(io.BytesIO(content), engine="openpyxl")
    named = [s for s in workbook.sheet_names if s.strip().lower() in ("patients", "doentes")]
    for sheet in named or workbook.sheet_names:
        top = pd.read_excel(workbook, sheet_name=sheet, header=None, nrows=HEADER_SEARCH_ROWS, dtype=object)
        header = _header_row(top.itertuples(index=False), names)
        if header is not None:
            return pd.read_excel(workbook, sheet_name=sheet, header=header, dtype=object), sheet, header
    sheet = (named or workbook.sheet_names)[0]                # no p-tau217 anywhere: reported by prepare_table
    return pd.read_excel(workbook, sheet_name=sheet, dtype=object), sheet, 0


def _read_csv(content: bytes, names) -> pd.DataFrame:
    text = _decode_csv(content)
    lines = text.splitlines()
    if lines and re.fullmatch(r"\W*sep=.\W*", lines[0].strip().lower()):        # "sep=;" line written for Excel
        lines = lines[1:]
    header, sep = 0, None
    for candidate in (";", ",", "\t"):
        position = _header_row(([c.strip(' "') for c in line.split(candidate)] for line in lines[:HEADER_SEARCH_ROWS]),
                               names)
        if position is not None:
            header, sep = position, candidate
            break
    if sep is None:
        sep = max((",", ";", "\t"), key=(lines[0] if lines else "").count)
    return pd.read_csv(io.StringIO("\n".join(lines[header:])), sep=sep, dtype=object)


def read_table(source: str | Path | BinaryIO | bytes, filename: str | None = None,
               header_names=HEADER_NAMES) -> pd.DataFrame:
    """Read an .xlsx/.xlsm or .csv file into a DataFrame (all cells as objects).

    For Excel workbooks the sheet called "Patients" is used if present, otherwise the first sheet that has a
    p-tau217 column. Title lines above the table are skipped.
    """
    if isinstance(source, (str, Path)):
        filename = filename or str(source)
        with open(source, "rb") as handle:
            content = handle.read()
    elif isinstance(source, bytes):
        content = source
    else:
        filename = filename or getattr(source, "name", None)
        content = source.read()
    if not filename:
        raise DataError(tr("Cannot determine the file type (missing file name)."))

    suffix = Path(filename).suffix.lower()
    if suffix == ".xls":
        raise DataError(tr("Old .xls format is not supported: open it in Excel and 'Save as' .xlsx."))
    if suffix not in {".xlsx", ".xlsm", ".csv", ".txt"}:
        raise DataError(tr("Unsupported file type '{suffix}'. Use .xlsx or .csv.", suffix=suffix))
    header = 0
    try:
        if suffix in {".xlsx", ".xlsm"}:
            df, sheet, header = _read_excel(content, header_names)
            source = {"kind": "excel", "sheet": sheet, "content": content}
        else:
            df = _read_csv(content, header_names)
            source = {"kind": "csv", "sheet": None, "content": content}
    except Exception as exc:                    # damaged file, password-protected file, other format renamed
        raise DataError(tr("The file could not be read ({kind}: {exc}). Is it a valid .xlsx/.csv file?",
                           kind=type(exc).__name__, exc=exc)) from exc

    df = df.dropna(axis=0, how="all").dropna(axis=1, how="all")
    df = df.loc[:, [not str(c).startswith("Unnamed") for c in df.columns]]
    # Excel row number of the header and of each patient, used to annotate the original file
    source["header_row"] = header + 1
    source["rows"] = [int(i) + header + 2 for i in df.index]
    df = df.reset_index(drop=True)
    df.attrs["source"] = source
    return df


# ---------------------------------------------------------------------------
# Cell parsers: return (value, note, error)
# ---------------------------------------------------------------------------
def _is_blank(value: Any) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    if value is pd.NA or value is pd.NaT:
        return True
    return isinstance(value, str) and value.strip().lower() in MISSING_TOKENS


def _text_key(value: Any) -> str:
    text = str(value).replace("ε", "e").replace("Ɛ", "e").replace("−", "-").replace("–", "-")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return text.strip().lower().replace(" ", "")


def parse_number(value: Any) -> tuple[float, str | None, str | None]:
    if _is_blank(value):
        return np.nan, None, None
    if isinstance(value, bool):
        return np.nan, None, tr("invalid number '{value}'", value=value)
    if isinstance(value, (int, float, np.integer, np.floating)):
        return float(value), None, None
    text = str(value).strip().replace(" ", "").replace(" ", "")
    note = None
    if text[:1] in "<>":
        note = tr("censored value '{text}' used as {value}", text=text, value=text[1:])
        text = text[1:].lstrip("=")
    if "," in text and "." not in text:          # Portuguese decimal comma: 0,25
        text = text.replace(",", ".")
    try:
        number = float(text)
    except ValueError:
        return np.nan, None, tr("invalid number '{value}'", value=value)
    if not math.isfinite(number):
        return np.nan, None, tr("invalid number '{value}'", value=value)
    return number, note, None


def parse_sex(value: Any) -> tuple[float, str | None, str | None]:
    if _is_blank(value):
        return np.nan, None, None
    key = _text_key(value)
    if key in SEX_VALUES:
        return float(SEX_VALUES[key]), None, None
    return np.nan, None, tr("invalid sex '{value}' (use M or F)", value=value)


def parse_binary(value: Any) -> tuple[float, str | None, str | None]:
    if _is_blank(value):
        return np.nan, None, None
    key = _text_key(value)
    if key in {"1.0", "0.0"}:
        key = key[0]
    if key in BINARY_VALUES:
        return float(BINARY_VALUES[key]), None, None
    return np.nan, None, tr("invalid yes/no value '{value}'", value=value)


def parse_apoe4(value: Any) -> tuple[float, str | None, str | None]:
    if _is_blank(value):
        return np.nan, None, None
    if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool):
        if float(value) in (0.0, 1.0, 2.0):
            return float(value), None, None
        match = APOE_GENOTYPE.match(f"{value:g}")               # genotype typed as a number: 34 = E3/E4
        if match and float(value).is_integer():
            return float(match.groups().count("4")), None, None
        return np.nan, None, tr("invalid APOE e4 allele count '{value}' (0, 1 or 2)", value=value)
    if isinstance(value, (dt.date, dt.datetime)) and {value.day, value.month} <= {2, 3, 4}:
        # Excel turns the genotype 3/4 into the date 3 April (or 4 March): both give the same two alleles
        return (float([value.day, value.month].count(4)),
                tr("Excel had turned the genotype into a date; read as E{a}/E{b}",
                   a=min(value.day, value.month), b=max(value.day, value.month)), None)
    key = re.sub(r"^([012])\.0$", r"\1", _text_key(value).replace("apoe", ""))
    if key in {"0", "1", "2"}:
        return float(key), None, None
    match = APOE_GENOTYPE.match(key)
    if match:
        return float(match.groups().count("4")), None, None
    if key in {"carrier", "yes", "sim", "positive", "positivo", "e4+"}:
        return 1.0, tr("APOE e4 'carrier' coded as 1 allele"), None
    if key in {"noncarrier", "non-carrier", "no", "nao", "negative", "negativo", "e4-"}:
        return 0.0, None, None
    return np.nan, None, tr("invalid APOE value '{value}' (use 0/1/2 or e.g. E3/E4)", value=value)


STAGE_VALUES = {
    "scd": 0, "subjectivecognitivedecline": 0, "subjective": 0, "dcs": 0, "decliniocognitivosubjetivo": 0,
    "demencialigeira": 2,
    "mci": 1, "mildcognitiveimpairment": 1, "dcl": 1, "defice cognitivo ligeiro": 1, "deficecognitivoligeiro": 1,
    "dementia": 2, "demencia": 2, "mild dementia": 2, "milddementia": 2, "ad dementia": 2,
}


STAGE_PATTERNS = {0: r"dcs|scd|subjetiv|subjectiv", 1: r"dcl|mci|cognitivoligeiro|mildcognitive", 2: r"demenc|dementia"}
STAGE_DOUBT = re.compile(r"\b(sem|nao|no|not|non|without|vs|versus|ou|or|pre|progr\w*|conver\w*|evolu\w*|exclu\w*|suspe\w*|prov\w*)\b|[?/]")


def _words(value: Any) -> str:
    text = unicodedata.normalize("NFKD", str(value)).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[-_]", " ", text.lower())


def parse_stage(value: Any) -> tuple[float, str | None, str | None]:
    """Clinical stage: 0 = SCD (subjective decline), 1 = MCI, 2 = dementia."""
    if _is_blank(value):
        return np.nan, None, None
    if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool):
        if float(value) in (0.0, 1.0, 2.0):
            return float(value), None, None
        return np.nan, None, tr("invalid clinical stage '{value}' (SCD, MCI or Dementia)", value=value)
    key = _text_key(value).replace("-", "")
    if key in STAGE_VALUES:
        return float(STAGE_VALUES[key]), None, None
    # Longer descriptions ("DCL amnestico", "Demencia moderada"): accepted when exactly one stage is named
    # and nothing negates, compares or questions it ("sem demencia", "DCL vs demencia", "DCL?").
    stages = {code for code, pattern in STAGE_PATTERNS.items() if re.search(pattern, key)}
    if len(stages) == 1 and not STAGE_DOUBT.search(_words(value)):
        code = stages.pop()
        return float(code), tr("clinical stage '{value}' read as {stage}", value=value,
                               stage=(tr("SCD"), tr("MCI"), tr("Dementia"))[code]), None
    return np.nan, None, tr("invalid clinical stage '{value}' (SCD, MCI or Dementia)", value=value)


EXCEL_EPOCH = dt.date(1899, 12, 30)
DATE_FORMATS = ("%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y-%m-%d", "%Y/%m/%d", "%d/%m/%y", "%d-%m-%y", "%d.%m.%y")


def parse_date(value: Any) -> tuple[float, str | None, str | None]:
    """Date as a day number (day first, as in Portugal). Future dates and dates before 1990 are errors."""
    if _is_blank(value):
        return np.nan, None, None
    day = None
    if isinstance(value, dt.datetime):                                    # also pandas Timestamps
        day = value.date()
    elif isinstance(value, dt.date):
        day = value
    elif isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool):
        if 30000 < float(value) < 80000:                                  # Excel serial number (unformatted cell)
            day = EXCEL_EPOCH + dt.timedelta(days=int(value))
    else:
        text = re.split(r"[ T]", str(value).strip())[0]                   # a time after the date is ignored
        for pattern in DATE_FORMATS:
            try:
                day = dt.datetime.strptime(text, pattern).date()
                break
            except ValueError:
                continue
    if day is None:
        return np.nan, None, tr("invalid date '{value}' (use day/month/year, e.g. 14/03/2026)", value=value)
    if day > dt.date.today() or day.year < 1990:
        return np.nan, None, tr("impossible date '{value}' (in the future or before 1990)", value=value)
    return float(day.toordinal()), None, None


PARSERS = {"date": parse_date, "numeric": parse_number, "sex": parse_sex, "binary": parse_binary, "apoe4": parse_apoe4,
           "stage": parse_stage}


def parse_label(value: Any) -> float:
    if _is_blank(value):
        return np.nan
    if isinstance(value, (int, float, np.integer, np.floating)) and not isinstance(value, bool):
        return float(value) if float(value) in (0.0, 1.0) else np.nan
    return float(LABEL_VALUES[_text_key(value)]) if _text_key(value) in LABEL_VALUES else np.nan


# ---------------------------------------------------------------------------
# Derived variables
# ---------------------------------------------------------------------------
def anemia_who(hemoglobin_g_dl, is_female):
    """WHO anaemia definition: haemoglobin < 12 g/dL (women) or < 13 g/dL (men). NaN if unknown."""
    hb = np.asarray(hemoglobin_g_dl, dtype=float)
    female = np.asarray(is_female, dtype=float)
    out = np.where(female == 1, hb < 12.0, hb < 13.0).astype(float)
    out[np.isnan(hb) | np.isnan(female)] = np.nan
    return out


def ckd_epi_2021(creatinine_mg_dl, age, is_female):
    """2021 CKD-EPI creatinine equation (race-free), mL/min/1.73 m²."""
    scr = np.asarray(creatinine_mg_dl, dtype=float)
    age = np.asarray(age, dtype=float)
    female = np.asarray(is_female, dtype=float) == 1
    kappa = np.where(female, 0.7, 0.9)
    alpha = np.where(female, -0.241, -0.302)
    ratio = scr / kappa
    return (142.0 * np.minimum(ratio, 1.0) ** alpha * np.maximum(ratio, 1.0) ** -1.200
            * 0.9938 ** age * np.where(female, 1.012, 1.0))


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------
def _match_columns(df: pd.DataFrame, cfg: dict) -> tuple[dict[str, str], list[str], list[str]]:
    lookup: dict[str, str] = {}          # any accepted name -> variable
    official: set[str] = set()           # the template's own names (English or Portuguese)
    cols = cfg["columns"]
    for name, target, aliases in [(cols["patient_id"], "__id__", cols.get("patient_id_aliases", [])),
                                  (cols["label"], "__label__", cols.get("label_aliases", [])),
                                  *[(spec.name, spec.name, spec.aliases) for spec in feature_specs(cfg)]]:
        for alias in aliases:
            lookup[normalize_name(alias)] = target
        for alias in [name, *pt_aliases(target)]:
            lookup[normalize_name(alias)] = target
            official.add(normalize_name(alias))

    found: dict[str, str] = {}
    unrecognized, messages = [], []
    # Template names win over aliases, whatever the order of the columns in the file.
    def key(header) -> str:                      # pandas renames a repeated header "x" to "x.1"
        base = re.sub(r"\.\d+$", "", str(header))
        header = base if base in df.columns else header
        # "p-tau217 (LCR)" is a CSF value: the bracket must not be dropped like a unit, or it would pass for plasma
        if IN_CSF.search(str(header)):
            full = normalize_name(re.sub(r"[()\[\]{}]", " ", str(header)))
            if lookup.get(full) or lookup.get(normalize_name(header)) != "__label__":
                return full
        return normalize_name(header)

    for header in sorted(df.columns, key=lambda h: key(h) not in official):
        target = lookup.get(key(header))
        if target is None:
            if not str(header).startswith(("AI ", "IA ")):  # columns added by a previous prediction run
                unrecognized.append(str(header))
        elif target in found:
            _refuse_conflict(df, target, found[target], header,
                             same_rank=(key(header) in official) == (key(found[target]) in official))
            messages.append(tr("Column '{header}' ignored: '{other}' already provides '{target}'.",
                               header=header, other=found[target],
                               target=cols["label"] if target == "__label__" else column_name(target)))
        else:
            found[target] = header
    unrecognized.sort(key=[str(c) for c in df.columns].index)
    return found, unrecognized, messages


IN_CSF = re.compile(r"[(\[{][^)\]}]*(lcr|csf|l[ií]quor|cerebrospinal|cefalorraquid)", re.IGNORECASE)


def _refuse_conflict(df: pd.DataFrame, target: str, first: str, second: str, same_rank: bool) -> None:
    """Two columns for p-tau217 (or, with equally good names, for the LP result) that disagree: never guess."""
    if target == "ptau217":
        parse = lambda v: parse_number(v)[0]                                                      # noqa: E731
    elif target == "__label__" and same_rank:
        parse = parse_label
    else:
        return
    a, b = (np.array([parse(v) for v in df[h]], dtype=float) for h in (first, second))
    if np.any(~np.isnan(a) & ~np.isnan(b) & (a != b)):
        raise DataError(tr("The columns '{a}' and '{b}' have the same meaning but different values. Delete or rename "
                           "the one that should not be used.", a=first, b=second))


def patient_key(patient_id: str) -> str:
    """Identifier used to recognise the same patient on several rows (spaces and case ignored)."""
    return re.sub(r"\s+", "", str(patient_id)).casefold()


SCORE_OUT_OF = re.compile(r"^\s*(\d+(?:[.,]\d+)?)\s*/\s*(\d+)\s*$")


def _parse_cell(spec: FeatureSpec, cell: Any) -> tuple[float, str | None, str | None]:
    if spec.type == "numeric" and isinstance(cell, str) and spec.max is not None:
        match = SCORE_OUT_OF.match(cell)                      # "27/30" for a score with maximum 30
        if match and float(match.group(2)) == float(spec.max):
            return float(match.group(1).replace(",", ".")), None, None
    if spec.compute == "ckd_epi_2021" and isinstance(cell, str) and cell.strip().startswith(">"):
        limit, _, error = parse_number(cell)                  # laboratories print ">60" or ">90"
        if error is None and limit < 90:                      # says only "not low": the value is unknown
            return np.nan, tr("'{value}' is not a measured value: computed from creatinine if possible, "
                              "otherwise treated as missing", value=cell.strip()), None
    return PARSERS[spec.type](cell)


def _check_range(spec: FeatureSpec, value: float) -> str | None:
    if np.isnan(value):
        return None
    if spec.min is not None and value < spec.min:
        return tr("{name} = {value:g} below plausible minimum {limit:g} {unit}", name=column_name(spec.name),
                  value=value, limit=spec.min, unit=spec.unit).strip()
    if spec.max is not None and value > spec.max:
        return tr("{name} = {value:g} above plausible maximum {limit:g} {unit}", name=column_name(spec.name),
                  value=value, limit=spec.max, unit=spec.unit).strip()
    return None


def prepare_table(df: pd.DataFrame, cfg: dict, require_label: bool = False) -> PreparedData:
    """Parse and check a raw patient table according to the configuration."""
    if df.empty:
        raise DataError(tr("The file contains no patient rows."))
    found, unrecognized, messages = _match_columns(df, cfg)
    specs = feature_specs(cfg)
    n = len(df)

    if "ptau217" not in found:
        raise DataError(tr("Required column 'ptau217' (plasma p-tau217, pg/mL) was not found."))
    if require_label and "__label__" not in found:
        raise DataError(tr("Training needs the lumbar-puncture result column '{label}' (Positive / Negative).",
                           label=column_name("__label__") if column_name("__label__") != "__label__"
                           else cfg["columns"]["label"]))

    # Patient identifiers
    if "__id__" in found:
        ids = []
        for i, value in enumerate(df[found["__id__"]]):
            if _is_blank(value):
                ids.append(f"row_{i + 2}")
                messages.append(tr("Excel row {row}: missing patient_id, using 'row_{row}'.", row=i + 2))
            else:
                text = str(value).strip()
                ids.append(text[:-2] if re.fullmatch(r"\d+\.0", text) else text)
    else:
        ids = [f"row_{i + 2}" for i in range(n)]
        messages.append(tr("No 'patient_id' column found: rows are identified by their Excel row number."))
    counts = Counter(patient_key(x) for x in ids)
    duplicated = sorted({x for x in ids if counts[patient_key(x)] > 1})
    if duplicated:
        messages.append(tr("Duplicated patient_id values: {ids}.", ids=", ".join(duplicated[:10])
                           + (" ..." if len(duplicated) > 10 else "")))

    row_issues: list[list[str]] = [[] for _ in range(n)]
    row_notes: list[list[str]] = [[] for _ in range(n)]
    row_issue_vars: list[list[str]] = [[] for _ in range(n)]
    bad_values: dict[str, list[str]] = {}
    table = pd.DataFrame(index=range(n))

    def add_issue(row: int, variable: str, text: str, cell: Any = None) -> None:
        row_issues[row].append(text)
        row_issue_vars[row].append(variable)
        if cell is not None:
            bad_values.setdefault(variable, []).append(str(cell))

    # 1) Read every variable present in the file
    for spec in specs:
        if spec.name not in found:
            table[spec.name] = np.nan
            continue
        values = np.full(n, np.nan)
        cells = list(df[found[spec.name]])
        if spec.type == "sex":
            codes = {_text_key(c) for c in cells if not _is_blank(c)}
            if "h" in codes:                                  # Homem / Mulher: here M means woman, not man
                if codes & {"f", "fem", "feminino", "female"} and "m" in codes:
                    messages.append(tr("Column '{header}' mixes H, M and F: M is ambiguous (Mulher or masculino) and "
                                       "was not used.", header=found[spec.name]))
                    cells = ["M (?)" if _text_key(c) == "m" else "homem" if _text_key(c) == "h" else c for c in cells]
                else:
                    messages.append(tr("Column '{header}' uses H/M: read as H = Homem (male), M = Mulher (female).",
                                       header=found[spec.name]))
                    cells = [{"h": "homem", "m": "mulher"}.get(_text_key(c), c) for c in cells]
        for i, cell in enumerate(cells):
            value, note, error = _parse_cell(spec, cell)
            if error:
                add_issue(i, spec.name, f"{column_name(spec.name)}: {error}", cell)
                continue
            if note:
                row_notes[i].append(f"{column_name(spec.name)}: {note}")
            problem = _check_range(spec, value)
            if problem:
                add_issue(i, spec.name, problem, cell)
                continue
            values[i] = value
        table[spec.name] = values

    # 2) Fill computed variables where they are blank
    for spec in specs:
        if spec.compute is None:
            continue
        target = table[spec.name].to_numpy(dtype=float).copy()
        if spec.compute == "anemia_who":
            computed = anemia_who(table["hemoglobin"], table["sex"])
            note = None
        elif spec.compute == "ckd_epi_2021":
            computed = ckd_epi_2021(table["creatinine"], table["age"], table["sex"])
            computed[table["sex"].isna().to_numpy() | table["age"].isna().to_numpy()] = np.nan
            note = tr("eGFR computed from creatinine (CKD-EPI 2021)")
        else:
            num, den = spec.ratio_parts
            with np.errstate(divide="ignore", invalid="ignore"):
                computed = table[num].to_numpy(float) / table[den].to_numpy(float)
            computed[~np.isfinite(computed)] = np.nan
            note = None
        fill = np.isnan(target) & ~np.isnan(computed)
        target[fill] = computed[fill]
        for i in np.flatnonzero(fill):
            if note:
                row_notes[i].append(note)
            problem = _check_range(spec, target[i])
            if problem:
                add_issue(i, spec.name, problem + tr(" (computed)"))
                target[i] = np.nan
        table[spec.name] = target

    # 3) p-tau217 is mandatory for every patient
    for i, value in enumerate(table["ptau217"]):
        if np.isnan(value) and not any(s.startswith("ptau217") for s in row_issues[i]):
            add_issue(i, "ptau217", tr("ptau217 missing (required)"))

    # 4) Absent / unrecognised columns
    absent = [s.name for s in specs if s.use_as_feature and s.compute is None and s.name not in found]
    if absent:
        messages.append(tr("Variables not present in this file (treated as missing): {names}.",
                           names=", ".join(column_name(a) for a in absent)))
    if unrecognized:
        messages.append(tr("Columns not used (not defined in config.yaml): {names}. To use a new variable, add it "
                           "to the 'features' list in config.yaml and retrain.", names=", ".join(unrecognized)))

    labels = None
    if "__label__" in found:
        cells = [str(v).strip() for v in df[found["__label__"]]]
        dash_is_negative = "+" in cells            # "-" means negative only in a column that also uses "+"
        labels = pd.Series([0.0 if dash_is_negative and c in {"-", "−", "–"} else parse_label(v)
                            for c, v in zip(cells, df[found["__label__"]])], dtype=float)
        dashes = sum(c in {"-", "−", "–"} for c in cells)
        if dashes:
            messages.append(
                tr("{n} lumbar-puncture result(s) written as '-' were read as Negative, because the column also "
                   "uses '+'.", n=dashes) if dash_is_negative else
                tr("{n} lumbar-puncture result(s) are '-' and were read as missing. If '-' means negative, write "
                   "Negative.", n=dashes))
        bad = [(ids[i], v) for i, v in enumerate(df[found["__label__"]])
               if not _is_blank(v) and np.isnan(labels[i])]
        for pid, v in bad[:20]:
            bad_values.setdefault("__label__", []).append(str(v))
            messages.append(tr("Patient {pid}: lumbar-puncture result '{value}' not understood (use Positive/Negative).",
                               pid=pid, value=v))
        if require_label and labels.notna().sum() == 0:
            raise DataError(tr("No usable lumbar-puncture results (Positive/Negative) were found."))

    columns_found = {k: str(v) for k, v in found.items() if not k.startswith("__")}
    return PreparedData(source=df.attrs.get("source"), ids=ids, table=table, labels=labels, raw=df,
                        row_issues=row_issues,
                        row_notes=row_notes, row_issue_vars=row_issue_vars, bad_values=bad_values,
                        messages=messages, columns_found=columns_found,
                        unrecognized_columns=unrecognized)


def load_patient_file(source, cfg: dict, require_label: bool = False, filename: str | None = None) -> PreparedData:
    spec = next(s for s in feature_specs(cfg) if s.name == "ptau217")
    names = HEADER_NAMES | {normalize_name(n) for n in (spec.name, *spec.aliases)}
    return prepare_table(read_table(source, filename=filename, header_names=names), cfg, require_label=require_label)


def in_grey_zone(ptau217: np.ndarray | pd.Series, cfg: dict) -> np.ndarray:
    gz = cfg["grey_zone"]
    values = np.asarray(ptau217, dtype=float)
    return (values >= gz["ptau217_lower"]) & (values <= gz["ptau217_upper"])
