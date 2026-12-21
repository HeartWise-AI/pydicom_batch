"""Check that every study recorded as done has files on disk.

`requests.completed` (and done_studies.txt) record what the archive *answered*. Before
the local-object check in scu.py, archives answered Success with 0 images and whole
years were marked done with nothing stored. Run this after each cycle or at the end:

    python tools/verify_on_disk.py --out-dir OUT [--layout PatientID/StudyInstanceUID/...]

It prints the number of done studies with no folder or an empty folder, and writes them
to OUT/done_but_missing.txt so they can be removed from done_studies.txt and re-pulled.
Directory listing only: no recursive find over the whole tree.
"""
import argparse
import os
import sys


def study_dirs(out_dir, layout):
    """Map StudyInstanceUID -> study folder, for layouts PatientID/StudyInstanceUID/... ."""
    parts = layout.split("/")
    if parts[:2] != ["PatientID", "StudyInstanceUID"]:
        raise SystemExit(f"unsupported layout {layout!r}: expected PatientID/StudyInstanceUID/...")
    found = {}
    for pid in os.listdir(out_dir):
        p = os.path.join(out_dir, pid)
        if not os.path.isdir(p) or pid in ("logs", "tmp"):
            continue
        for uid in os.listdir(p):
            found[uid] = os.path.join(p, uid)
    return found


def has_files(path):
    for _, _, files in os.walk(path):
        if files:
            return True
    return False


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--layout", default="PatientID/StudyInstanceUID/SeriesInstanceUID")
    a = ap.parse_args(argv)
    done_file = os.path.join(a.out_dir, "done_studies.txt")
    done = set(open(done_file).read().split()) if os.path.exists(done_file) else set()
    found = study_dirs(a.out_dir, a.layout)
    missing = sorted(u for u in done if u not in found or not has_files(found[u]))
    with open(os.path.join(a.out_dir, "done_but_missing.txt"), "w") as f:
        f.write("\n".join(missing) + ("\n" if missing else ""))
    print(f"verify_on_disk: {len(done)} done, {len(done) - len(missing)} on disk, {len(missing)} missing")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
