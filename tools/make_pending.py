"""Resume list for a long C-MOVE pull, built outside the library.

`main.py -o c-move` starts every run in overwrite mode: it rebuilds requests.whole and
deletes requests.completed. A pull that runs in 3 h cycles would therefore start again
from the first study each cycle. Run this before each cycle instead:

1. Fold the StudyInstanceUIDs in <out>/requests.completed into <out>/done_studies.txt.
   The file is written atomically and the previous copy is kept as done_studies.txt.bak.
2. Write the pending batch file = master list minus done studies, keeping only the key
   columns, so that descriptive columns (PatientName, StudyDescription…) never become
   C-MOVE identifiers.
3. Exit 1 when nothing is pending, so a shell loop can stop on it.

    python tools/make_pending.py --out-dir OUT --master master.csv --pending OUT/pending.csv
"""
import argparse
import os
import re
import shutil
import sys

import pandas as pd

UID = re.compile(r"StudyInstanceUID=([0-9.]+)")


def read_done(out_dir):
    done_file = os.path.join(out_dir, "done_studies.txt")
    done = set(open(done_file).read().split()) if os.path.exists(done_file) else set()
    completed = os.path.join(out_dir, "requests.completed")
    if os.path.exists(completed):
        done |= set(UID.findall(open(completed).read()))
    return done


def write_done(out_dir, done):
    done_file = os.path.join(out_dir, "done_studies.txt")
    if os.path.exists(done_file):
        shutil.copy2(done_file, done_file + ".bak")
    with open(done_file + ".tmp", "w") as f:
        f.write("\n".join(sorted(done)) + ("\n" if done else ""))
    os.replace(done_file + ".tmp", done_file)


def make_pending(out_dir, master, pending, keys):
    done = read_done(out_dir)
    write_done(out_dir, done)
    m = pd.read_csv(master, dtype=str).dropna(subset=["StudyInstanceUID"])
    m = m[m.StudyInstanceUID != "*"].drop_duplicates("StudyInstanceUID")
    p = m[~m.StudyInstanceUID.isin(done)]
    p[[k for k in keys if k in p.columns]].to_csv(pending, index=False)
    return len(m), len(done & set(m.StudyInstanceUID)), len(p)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", required=True, help="the c-move output directory (holds requests.completed)")
    ap.add_argument("--master", required=True, help="CSV of every study to pull (needs StudyInstanceUID)")
    ap.add_argument("--pending", required=True, help="batch file the c-move config's elements_batch_file points to")
    ap.add_argument("--keys", default="PatientID,StudyInstanceUID,StudyDate",
                    help="columns kept in the pending file (StudyDate only orders the run by month)")
    a = ap.parse_args(argv)
    listed, done, pending = make_pending(a.out_dir, a.master, a.pending, a.keys.split(","))
    print(f"make_pending: {listed} listed, {done} done, {pending} pending", flush=True)
    return 0 if pending else 1


if __name__ == "__main__":
    sys.exit(main())
