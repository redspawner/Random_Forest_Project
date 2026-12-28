"""Loading and validation of ``config.yaml``."""

from __future__ import annotations

import copy
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / "config.yaml"

FEATURE_TYPES = {"numeric", "sex", "apoe4", "binary", "stage", "date"}
RATIO_PATTERN = re.compile(r"^\s*([A-Za-z_][A-Za-z0-9_]*)\s*/\s*([A-Za-z_][A-Za-z0-9_]*)\s*$")


class ConfigError(ValueError):
    """Raised when config.yaml is malformed."""


UNIT_AT_END = re.compile(r"[\s_,;-]+(p|n|u|µ|μ|m|k)?(g|mol|ui|iu)\s*/\s*(d|m)?l\s*$", re.IGNORECASE)


def normalize_name(name: Any) -> str:
    """Normalise a column header so that small spelling differences still match.

    "p-Tau217 (pg/mL)" -> "ptau217", "Aβ42" -> "ab42", "Idade" -> "idade".
    Text inside brackets (usually units) and a concentration unit at the end ("ptau217 pg/mL") are ignored.
    """
    text = str(name)
    text = re.sub(r"\(.*?\)|\[.*?\]|\{.*?\}", "", text)
    text = UNIT_AT_END.sub("", text)
    text = text.replace("β", "b").replace("ß", "b").replace("ε", "e")
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", text.lower())


@dataclass
class FeatureSpec:
    name: str
    type: str = "numeric"
    description: str = ""
    unit: str = ""
    min: float | None = None
    max: float | None = None
    example: Any = None
    compute: str | None = None
    use_as_feature: bool = True
    in_template: bool = True
    training_only: bool = False              # known only after the LP (CSF values, LP date): never a model variable
    aliases: list[str] = field(default_factory=list)

    @property
    def ratio_parts(self) -> tuple[str, str] | None:
        if self.compute is None:
            return None
        match = RATIO_PATTERN.match(self.compute)
        return (match.group(1), match.group(2)) if match else None


def feature_specs(cfg: dict) -> list[FeatureSpec]:
    return [FeatureSpec(**spec) for spec in cfg["features"]]


def model_feature_names(cfg: dict) -> list[str]:
    """Variables offered to the model (before dropping columns absent from the data)."""
    return [spec.name for spec in feature_specs(cfg) if spec.use_as_feature]


def load_config(path: str | Path | None = None) -> dict:
    path = Path(path) if path else DEFAULT_CONFIG_PATH
    with open(path, encoding="utf-8") as handle:
        cfg = yaml.safe_load(handle)
    validate_config(cfg)
    return cfg


def validate_config(cfg: dict) -> None:
    for section in ("columns", "grey_zone", "decision", "validation", "random_forest", "features"):
        if section not in cfg:
            raise ConfigError(f"config.yaml: missing section '{section}'")

    from .estimators import MODEL_TYPES

    for kind in [*(cfg.get("model_types") or []), *filter(None, [cfg.get("preselected_model")])]:
        if kind not in MODEL_TYPES:
            raise ConfigError(f"config.yaml: model_types / preselected_model: unknown model '{kind}' (choose from {', '.join(MODEL_TYPES)})")
    if cfg.get("model_type") and cfg["model_type"] not in MODEL_TYPES:
        raise ConfigError(f"config.yaml: unknown model_type '{cfg['model_type']}'")

    gz = cfg["grey_zone"]
    if not 0 <= gz["ptau217_lower"] < gz["ptau217_upper"]:
        raise ConfigError("config.yaml: grey_zone.ptau217_lower must be < ptau217_upper")

    dec = cfg["decision"]
    for key in ("target_ppv", "target_npv", "confidence_level"):
        if not 0.5 < float(dec[key]) < 1:
            raise ConfigError(f"config.yaml: decision.{key} must be between 0.5 and 1")
    if not 0 < float(dec["max_missing_fraction"]) <= 1:
        raise ConfigError("config.yaml: decision.max_missing_fraction must be in (0, 1]")

    seen: dict[str, str] = {}
    specs = []
    for raw in cfg["features"]:
        try:
            spec = FeatureSpec(**raw)
        except TypeError as exc:  # unknown key in a feature block
            raise ConfigError(f"config.yaml: invalid feature block {raw}: {exc}") from exc
        if spec.type not in FEATURE_TYPES:
            raise ConfigError(f"config.yaml: feature '{spec.name}' has unknown type '{spec.type}'")
        for alias in [spec.name, *spec.aliases]:
            key = normalize_name(alias)
            if key in seen and seen[key] != spec.name:
                raise ConfigError(
                    f"config.yaml: '{alias}' of feature '{spec.name}' clashes with feature '{seen[key]}'"
                )
            seen[key] = spec.name
        specs.append(spec)

    for spec in specs:
        if spec.use_as_feature and (spec.training_only or spec.type == "date" or spec.name.startswith("csf_")):
            raise ConfigError(f"config.yaml: '{spec.name}' cannot be a model variable (use_as_feature must be false): "
                              "CSF values and dates come from the lumbar puncture the model is meant to avoid")
    names = {spec.name for spec in specs}
    _validate_lp_check(cfg.get("lp_check") or {}, names)
    for flag in dec.get("red_flags", []) or []:
        if flag not in names:
            raise ConfigError(f"config.yaml: red flag '{flag}' is not defined under features")
    if "ptau217" not in names:
        raise ConfigError("config.yaml: a feature named 'ptau217' is required (it defines the grey zone)")
    for spec in specs:
        if spec.compute is None:
            continue
        if spec.compute == "anemia_who":
            missing = {"hemoglobin", "sex"} - names
            if missing:
                raise ConfigError(f"config.yaml: anemia_who needs features {sorted(missing)}")
            continue
        if spec.compute == "ckd_epi_2021":
            missing = {"creatinine", "age", "sex"} - names
            if missing:
                raise ConfigError(f"config.yaml: ckd_epi_2021 needs features {sorted(missing)}")
            continue
        parts = spec.ratio_parts
        if parts is None:
            raise ConfigError(
                f"config.yaml: feature '{spec.name}': compute must be 'colA / colB', 'ckd_epi_2021' or 'anemia_who'"
            )
        for part in parts:
            if part not in names:
                raise ConfigError(f"config.yaml: feature '{spec.name}' uses unknown column '{part}'")


def _validate_lp_check(section: dict, names: set[str]) -> None:
    cutoffs = section.get("cutoffs") or {}
    for name, rule in cutoffs.items():
        if name not in names:
            raise ConfigError(f"config.yaml: lp_check: '{name}' is not defined under features")
        if rule.get("abnormal") not in ("below", "above"):
            raise ConfigError(f"config.yaml: lp_check.cutoffs.{name}.abnormal must be 'below' or 'above'")
        if rule.get("value") is not None and not float(rule["value"]) > 0:
            raise ConfigError(f"config.yaml: lp_check.cutoffs.{name}.value must be a positive number or null")
    for name in section.get("positive_requires") or []:
        if name not in cutoffs:
            raise ConfigError(f"config.yaml: lp_check.positive_requires: '{name}' has no entry in lp_check.cutoffs")
    if not 0 <= float(section.get("borderline_margin") or 0) < 1:
        raise ConfigError("config.yaml: lp_check.borderline_margin must be between 0 and 1")
    for check in ("contradictory", "borderline", "interval"):
        if section.get(check, "flag") not in ("flag", "exclude"):
            raise ConfigError(f"config.yaml: lp_check.{check} must be 'flag' or 'exclude'")


def config_snapshot(cfg: dict) -> dict:
    return copy.deepcopy(cfg)
