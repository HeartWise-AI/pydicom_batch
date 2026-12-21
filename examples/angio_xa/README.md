# Example: one year of coronary angiograms (XA)

This is how the 2026 DeepCORO pull was run (about 9,000 studies; it needs several nights inside a 17:00–07:30 window). Read [docs/long-running-pulls.md](../../docs/long-running-pulls.md) first.

Copy `pull.yml` to an untracked path and fill in the PACS address, AE titles, TLS files and your output folder. Below, `OUT` is the output folder.

```bash
OUT=/data/angio_2026; CFG=$OUT/pull.yml
mkdir -p $OUT/logs

# 1. Every XA study of the year (5-day chunks; stdin closed so no prompt can block it)
python main.py -c $CFG -o c-find < /dev/null > $OUT/logs/cfind.log 2>&1

# 2. Master list. Most XA studies have no StudyDescription, so keep the empty ones from the cath lab
#    (accession prefix) and those of patients in the procedure reports. Compare the count with the reports.
python tools/select_studies.py --cfind $OUT/cfind_all.csv --master $OUT/master.csv \
  --include 'CORO|ANGIO.*CARD|ICP|PCI|DILAT|FFR|IVUS|OCT|CATH.*G' \
  --exclude 'PERIPH|CEREB|RENAL|TAVI|TAVR|MITRA|EP |ABLAT|PACEMAKER|STIMUL' \
  --blank-accession-prefixes HE --patients $OUT/report_patients.txt

# 3. The pull: 3 h cycles, resumed from done_studies.txt, only inside the window
touch /path/to/other/pipeline/PAUSE_FLAG     # first pause any other pull that uses the same local port
OUT=$OUT CONFIG=$CFG MASTER=$OUT/master.csv PENDING=$OUT/pending.csv PORT=4000 \
  tmux new-session -d -s xa_pull "bash tools/cmove_loop.sh >> $OUT/logs/loop.log 2>&1"

# 4. While it runs
OUT=$OUT MASTER=$OUT/master.csv CONFIG=$CFG bash tools/pull_status.sh    # one line, cheap enough for cron
python tools/reorganize_tmp.py --out-dir $OUT                             # after a cycle was killed
python tools/verify_on_disk.py --out-dir $OUT                             # done studies that have no files

# Stop after the current cycle
touch $OUT/STOP
```

The `--include` and `--exclude` patterns and the `HE` prefix belong to one hospital's cath lab. Check them against your own C-FIND output: look at `StudyDescription` value counts and at the excluded file before pulling.

After the pull, building the dataset (DICOM to video, report merge, parquet, view and phase models) is done by the angio pipeline in `HeartWise-AI/DicomVideoProcessing` (`pipelines/angio`).
