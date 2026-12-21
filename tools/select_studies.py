"""Turn a C-FIND database file into the master list of studies to C-MOVE.

StudyDescription is often empty (for MHI coronary angiography in 2026, 89% of XA studies),
so a keyword filter alone silently drops most of the cohort. Keep a study when:

  - its StudyDescription matches --include and not --exclude, or
  - its StudyDescription is empty and its AccessionNumber starts with one of --blank-accession-prefixes, or
  - its StudyDescription is empty and its PatientID is in --patients (e.g. the patients of the procedure reports).

Always compare the kept count with an independent count (reports, last year's pull) before pulling.

    python tools/select_studies.py --cfind OUT/cfind_all.csv --master OUT/master.csv \
        --include 'CORO|ANGIO.*CARD|PCI' --exclude 'PERIPH|CEREB|TAVI' \
        --blank-accession-prefixes HE --patients reports_patient_ids.txt
"""
import argparse
import sys

import pandas as pd


def select(d, include=None, exclude=None, blank_prefixes=(), patients=None):
    d = d.dropna(subset=["StudyInstanceUID"])
    d = d[d.StudyInstanceUID != "*"].drop_duplicates("StudyInstanceUID")
    desc = d.get("StudyDescription", pd.Series("", index=d.index)).fillna("").str.upper()
    keep = pd.Series(False, index=d.index)
    if include:
        keep |= desc.str.contains(include, regex=True)
        if exclude:
            keep &= ~desc.str.contains(exclude, regex=True)
    blank = desc.str.strip() == ""
    if blank_prefixes:
        acc = d.get("AccessionNumber", pd.Series("", index=d.index)).fillna("")
        keep |= blank & acc.str.startswith(tuple(blank_prefixes))
    if patients:
        keep |= blank & d.PatientID.isin(set(patients))
    return d[keep], d[~keep]


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cfind", required=True, help="C-FIND database_file (CSV)")
    ap.add_argument("--master", required=True, help="output: studies to pull")
    ap.add_argument("--excluded", help="output: studies left out (default: <master>_excluded.csv)")
    ap.add_argument("--include", help="regex on upper-cased StudyDescription")
    ap.add_argument("--exclude", help="regex on upper-cased StudyDescription, applied to --include matches")
    ap.add_argument("--blank-accession-prefixes", nargs="*", default=[])
    ap.add_argument("--patients", help="text file, one PatientID per line")
    a = ap.parse_args(argv)
    d = pd.read_csv(a.cfind, dtype=str)
    pts = open(a.patients).read().split() if a.patients else None
    kept, out = select(d, a.include, a.exclude, a.blank_accession_prefixes, pts)
    kept.sort_values("StudyDate" if "StudyDate" in kept else "StudyInstanceUID").to_csv(a.master, index=False)
    out.to_csv(a.excluded or a.master.replace(".csv", "_excluded.csv"), index=False)
    blank = (d.get("StudyDescription", pd.Series(dtype=str)).fillna("").str.strip() == "").mean()
    print(f"select_studies: {len(kept)} kept, {len(out)} excluded; {blank:.0%} of C-FIND rows have no StudyDescription")
    return 0


if __name__ == "__main__":
    sys.exit(main())
