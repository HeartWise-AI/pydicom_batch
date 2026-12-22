"""Move files a killed cycle left in <out>/tmp into the output layout.

The storage SCP writes each received object to tmp/<uuid>.dcm and moves it into place
later. A cycle stopped by `timeout`, a crash or a kill leaves files behind. Run this
after each cycle (or hourly with --watch, as DeepEcho does):

    python tools/reorganize_tmp.py --out-dir OUT \
        --layout PatientID/StudyInstanceUID/SeriesInstanceUID --filename SOPInstanceUID

- Only files older than --min-age seconds are touched, so a live cycle's writers are not raced.
- A truncated file (uncompressed PixelData shorter than Rows x Columns x frames x samples x bytes)
  is left in tmp and reported, never moved into the dataset.
- An existing destination is never overwritten: an identical-size duplicate in tmp is deleted,
  a different one is left in tmp and reported.
- Use SOPInstanceUID as the filename. InstanceNumber is not unique across series and silently
  overwrites files when the layout stops at the study level.
"""
import argparse
import glob
import os
import sys
import time
from multiprocessing import Pool

import pydicom


def complete(ds):
    if "PixelData" not in ds or ds.file_meta.TransferSyntaxUID.is_compressed:
        return True
    need = (int(ds.Rows) * int(ds.Columns) * int(getattr(ds, "NumberOfFrames", 1) or 1)
            * int(getattr(ds, "SamplesPerPixel", 1)) * ((int(ds.BitsAllocated) + 7) // 8))
    return len(ds.PixelData) >= need


def move_one(args):
    path, out_dir, layout, filename = args
    try:
        ds = pydicom.dcmread(path)
        if not complete(ds):
            return "truncated", path
        parts = [str(getattr(ds, k, "") or "") for k in layout.split("/")]
        name = str(getattr(ds, filename, "") or "")
        if not all(parts) or not name:
            return "missing-tags", path
        dest_dir = os.path.join(out_dir, *parts)
        dest = os.path.join(dest_dir, name + ".dcm")
        if os.path.exists(dest):
            if os.path.getsize(dest) == os.path.getsize(path):
                os.remove(path)
                return "duplicate", path
            return "conflict", path
        os.makedirs(dest_dir, exist_ok=True)
        os.replace(path, dest)
        return "moved", path
    except Exception as e:  # unreadable: leave it for a person to look at
        return f"error:{type(e).__name__}", path


def age(path, now):
    try:
        return now - os.path.getmtime(path)
    except FileNotFoundError:  # a live writer moved it after the listing
        return -1


def run(out_dir, layout, filename, min_age, workers):
    now = time.time()
    files = [f for f in glob.glob(os.path.join(out_dir, "tmp", "*.dcm")) if age(f, now) >= min_age]
    if not files:
        return {}
    with Pool(workers) as pool:
        res = pool.map(move_one, [(f, out_dir, layout, filename) for f in files], chunksize=50)
    counts = {}
    for status, path in res:
        counts[status] = counts.get(status, 0) + 1
        if status not in ("moved", "duplicate"):
            print(f"left in tmp ({status}): {os.path.basename(path)}")
    return counts


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out-dir", required=True)
    ap.add_argument("--layout", default="PatientID/StudyInstanceUID/SeriesInstanceUID")
    ap.add_argument("--filename", default="SOPInstanceUID")
    ap.add_argument("--min-age", type=int, default=900, help="seconds since last write (default 15 min)")
    ap.add_argument("--workers", type=int, default=4)
    ap.add_argument("--watch", type=int, default=0, help="repeat every N seconds")
    a = ap.parse_args(argv)
    while True:
        print(f"reorganize_tmp: {run(a.out_dir, a.layout, a.filename, a.min_age, a.workers) or 'nothing to move'}", flush=True)
        if not a.watch:
            return 0
        time.sleep(a.watch)


if __name__ == "__main__":
    sys.exit(main())
