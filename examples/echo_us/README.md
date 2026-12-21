# Example: a multi-year echocardiogram (US) archive

This is how the DeepEcho pull was run: 2009–2025, one year at a time, several hundred thousand studies. Read [docs/long-running-pulls.md](../../docs/long-running-pulls.md) first.

The same tools as for angiography apply, run once per year with `OUT=/data/echo/<YEAR>`. What is specific to echo:

- **One year at a time.** The years share the local port. A wrapper moves on to the next year when the current one reaches its done threshold (DeepEcho used 90%). About 8–10% of echo studies never return images, so 100% is never reached. Without the threshold and the no-progress stop in `cmove_loop.sh`, the loop re-requests those studies forever.
- **Threads.** 10 threads was the stable maximum on this PACS. For years stored on the archive's slow tier, use 2 threads (50–120 studies an hour).
- **Layout.** Use `PatientID/StudyInstanceUID/SeriesInstanceUID/SOPInstanceUID.dcm`. DeepEcho's first layout (`PatientID/StudyInstanceUID/InstanceNumber.dcm`) can overwrite files across series.
- **Conversion runs separately.** MP4 conversion and the `tmp/` sweep run as their own watchers (`tools/reorganize_tmp.py --watch 3600`), never inside the retrieval process.
- **Supervision.** The echo pipeline ran for months. In a container, crond can die (bash as PID 1), so keep a `flock`-guarded watchdog plus a per-minute cron line that revive each other. Each must honour the pipeline's stop flag. Report progress with `tools/pull_status.sh` (line counts only) through a Slack webhook.

```bash
for Y in 2015 2016; do
  sed "s/2015/$Y/g" examples/echo_us/pull.yml > /secure/echo_$Y.yml      # fill in PACS, AE and TLS first
  OUT=/data/echo/$Y; mkdir -p $OUT/logs
  python main.py -c /secure/echo_$Y.yml -o c-find < /dev/null
  python tools/select_studies.py --cfind $OUT/cfind_all.csv --master $OUT/master.csv --include '.'
done
# then, one year at a time:
OUT=/data/echo/2015 CONFIG=/secure/echo_2015.yml MASTER=/data/echo/2015/master.csv PENDING=/data/echo/2015/pending.csv \
  WINDOW_START=1600 WINDOW_END=0730 tmux new-session -d -s echo_pull "bash tools/cmove_loop.sh >> /data/echo/2015/logs/loop.log 2>&1"
```

`--include '.'` keeps every study that has a description. An echo C-FIND is already restricted by `ModalitiesInStudy=US`. Add `--blank-accession-prefixes` for your echo lab if descriptions are missing.
