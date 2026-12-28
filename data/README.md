# data/

* `synthetic/`, `default_training/` - artificial patients (safe to share, **not real data**). `external/` - public open data.
* Put real cohort files in `data/real/`. Git ignores every spreadsheet and CSV wherever it is saved, except the
  public files that are listed one by one in `.gitignore`, so patient data cannot be committed by accident.
  Use pseudonymised identifiers only.
