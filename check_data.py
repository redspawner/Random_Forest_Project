"""Check a patient file before training: what is understood, what is not, and which patients would be used.

    python check_data.py data/real/my_cohort.xlsx
    python check_data.py data/real/my_cohort.xlsx --excel outputs/data_check.xlsx

Nothing is trained and the file is not changed. The report can contain patient identifiers: keep it local.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from greyzone_rf.config import load_config
from greyzone_rf.data import DataError, load_patient_file
from greyzone_rf.datacheck import check_data, data_check_excel
from greyzone_rf.i18n import tr


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("file", help="patient file (.xlsx or .csv)")
    parser.add_argument("--config", default=None, help="alternative config.yaml")
    parser.add_argument("--excel", default=None, help="also write the report to this Excel file")
    parser.add_argument("--all-lp", action="store_true", help="count the patients as for train.py --all-lp")
    args = parser.parse_args()
    cfg = load_config(args.config)
    if args.all_lp:
        cfg["grey_zone"]["train_only_on_grey_zone"] = False
    try:
        result = check_data(load_patient_file(args.file, cfg), cfg)
    except (DataError, OSError) as exc:
        print(tr("ERROR: {exc}", exc=exc), file=sys.stderr)
        return 1
    for key in ("patients", "columns", "repeated", "lp_checks"):
        if len(result[key]):
            print(result[key].to_string(index=False), end="\n\n")
    for title, key in ((tr("Problems"), "problems"), (tr("Notes"), "notes")):
        if result[key]:
            print(title + ":\n" + "\n".join(f"- {text}" for text in result[key]) + "\n")
    if args.excel:
        Path(args.excel).parent.mkdir(parents=True, exist_ok=True)
        Path(args.excel).write_bytes(data_check_excel(result))
        print(args.excel)
    return 0


if __name__ == "__main__":
    sys.exit(main())
