# Long-running PACS pulls: the playbook

These rules come from two HeartWise pulls from a hospital PACS:

- **DeepEcho:** echocardiograms (US) for 2009–2025, hundreds of thousands of studies, run for most of 2026.
- **DeepCORO:** the 2026 coronary angiograms (XA), about 9,000 studies, started December 2026.

Each rule says what went wrong without it. The scripts in [`tools/`](../tools) apply the rules. Worked setups are in [`examples/angio_xa`](../examples/angio_xa) and [`examples/echo_us`](../examples/echo_us).

Keep real hostnames, ports, AE titles, Slack IDs and patient identifiers out of this repo (see the README).

## The setup in one picture

```
C-FIND (5-day chunks)  ->  select_studies.py  ->  master.csv          (fixed for the whole pull)
                                                     |
      cmove_loop.sh (tmux) -- every cycle:  make_pending.py -> pending.csv -> main.py -o c-move (3 h max)
                                                     |                                  |
                                             done_studies.txt  <-  requests.completed   +-> tmp/ -> layout
                                                     |
                     pull_status.sh (cron / Slack)   verify_on_disk.py   reorganize_tmp.py
```

## 1. Choosing what to pull

1. **Query in small date chunks, into a clean folder, with stdin closed.** `main.py -o c-find` splits the range into 5-day chunks, and a capped chunk is split again for retry. The archive caps a C-FIND at a few thousand matches. If the output folder already exists, older versions asked an interactive resume-or-overwrite question, which crashes without a terminal. Run `... < /dev/null`.
2. **Don't select on StudyDescription alone.** In the 2026 XA query, 89% of studies had an empty description. A keyword filter kept 464 studies out of the real 9,353. Use `tools/select_studies.py`, which also keeps:
   - empty-description studies whose accession number has the department's prefix;
   - empty-description studies of patients who appear in the procedure reports.
3. **Check the kept count against an independent count before pulling.** Compare it with the number of procedure reports for the period, or with last year's pull (8,810 XA studies in 2025). A shortfall of 10× is visible immediately.
4. **Freeze the master list** and keep earlier versions next to it (`master_v1_desc_only.csv`, …). The pull works against that one file.

## 2. One pull per local port

5. **One C-MOVE pipeline per local AE and port at a time.** Two pipelines that share a storage port fail to bind and take turns on the port. Worse, when one pipeline dies mid-move, the archive keeps pushing that study to whoever holds the port, so files from one pull end up in the other's folder. If you need to run pulls in parallel, register a second AE and port with the PACS.
6. **Pausing a pipeline means a stop flag that every launcher honours.** On 2026-11-27 the echo loop was stopped by hand. A 6-hourly status script that "keeps services alive" restarted it 3 hours later, and it then ran unnoticed for three weeks (see rule 9). It happened again when the angio pull took the port. Every cron job, watchdog and status script that can start a pipeline must check the same flag file first. `cmove_loop.sh` stops at `$OUT/STOP`.
7. **Stop processes by PID, then check the port.**
   - `tmux kill-session` leaves the python running, still holding the port.
   - `pkill -f <pattern>` matches the shell that runs it unless the pattern excludes itself (write `run_loo[p]\.sh`). It can also match the tmux server, whose command line keeps the first session's command, which kills every session.
   - Containers often have no `fuser`, `ss` or `lsof`: read `/proc/net/tcp` instead (port 4000 is `:0FA0`, listening state `0A`). `cmove_loop.sh` does this.

## 3. Resuming and stopping

8. **Resume outside the library.** `main.py -o c-move` always starts in overwrite mode: it rebuilds `requests.whole` and deletes `requests.completed`. With 3-hour cycles, every cycle would start again from the first study. A 9,000-study list would never finish, and each rebuild took about 35 minutes on NFS while the list was written one row at a time. `tools/make_pending.py` runs before every cycle:
   - it folds `requests.completed` into `done_studies.txt`, which is written atomically with a `.bak` copy;
   - it writes a pending batch file holding only the key columns (PatientID, StudyInstanceUID, StudyDate).
   Keep descriptive columns out of the batch file, or they become C-MOVE identifiers.
   - Move `requests.failed` aside before every cycle. When that file exists, `main.py -o c-move` retries only the requests in it and ignores the batch file. On 2026-12-20 a 9,353-study pull stopped this way after 241 studies: three cycles of 16 s, each retrying the same 2 failed studies. `cmove_loop.sh` archives the file to `logs/failed_archive/`; its studies stay pending.
   - Write the request list in one open (`dicts_to_csv` in `scu.py`). On 2026-12-22 another job with 40 readers slowed each NFS append to about 3 s, so two 3-hour cycles in a row ended before sending a request. After pausing that job, an append took about 0.15 s.
   - Do not run `find` over the output tree from a status line or a short timer. When one scan outlasts the interval, copies pile up and slow the share.
9. **Stop when a full cycle makes no progress.** About 8–10% of echo studies come back Success with 0 images on every try. The echo loop re-requested the same 26 studies every ~76 s for three weeks, about 600,000 C-MOVEs, and the status report said "up" and "delta 0" every 6 hours. `cmove_loop.sh` exits when a cycle that ended normally (not by `timeout`) gained nothing. Treat a status that says "running" with zero progress as an alert.
10. **A Success with zero images is a failure.** On 2026-07-10 the local SCP stopped receiving. 46,000 moves returned Success with 0 sub-operations, and two years were marked 100% done with nothing on disk. `scu.py` now counts a study as completed only when the local receiver has stored its objects (`move_tracker.py`). Even so, check the disk with `tools/verify_on_disk.py`, and treat a sudden jump in completions as suspect until the disk agrees.
    - Success also does not mean the files left `tmp/`. The receiver writes to `tmp/` and a queue moves files into place, so a cycle killed at its time cap leaves its backlog there. In the 2026 angio pull about 20,900 files were left this way while their studies were marked done. `cmove_loop.sh` now runs `reorganize_tmp.py` after every cycle, and `make_pending.py` marks a study done only when it has a file on disk (`--recheck` tests the ones already marked).
11. **Judge completeness on unique StudyInstanceUIDs, not line counts.** One year's `requests.whole` had 27,235 rows but 26,856 unique studies, so a line-count check showed "in progress" forever.

## 4. Cycles, pacing and the PACS

12. **Cap each cycle at 3 hours: `timeout -k 30 10800`.** pynetdicom's memory grows by 25–30 GB an hour in long runs. One run reached 306 GB in about 20 hours, and its throughput fell from 170 to 15 studies an hour.
13. **Back off between retries, and never restart quickly.** On 2026-08-11 a watchdog restarted every 2.5 minutes and 10 threads retried associations every second. The resulting storm, about 500 connection resets a minute, made the PACS reset every association from our AE until the churn stopped. The library now backs off from 2 to 60 s. `cmove_loop.sh` waits 60 s after a crash and 15 s after a normal recycle, and gives up after 3 quick crashes in a row.
14. **Threads: about 10 at most.** With 10 threads, about 130 studies an hour went through with no rejections; 16 threads gave 87 rejections in 5 minutes and half the throughput. Use 2 threads for studies on the archive's slow tier.
15. **Respect a quiet-hours window if the PACS team asks for one.** The angio pull starts cycles only between 17:00 and 07:30 (`WINDOW_START`/`WINDOW_END`) and sleeps the rest of the time instead of rebuilding requests. Note that `schedule:` in the config only pauses between requests: a move that has already started runs past the end of the window.

## 5. Supervising and monitoring

16. **Run the loop in tmux under a supervisor that brings dead sessions back, and honours the stop flag (rule 6).**
    - In containers whose PID 1 is a shell, crond itself dies. The echo pipeline lost 12 days once and 8 days another time.
    - The fix was a pair of supervisors that revive each other: a `flock`-guarded watchdog plus a per-minute cron line.
    - Start long-lived children with `9>&-` so they don't inherit the lock.
    - Use an absolute interpreter path in anything cron starts. A bare `python3` loaded an environment without pandas.
17. **Restart on lack of progress, not on a quiet log.** In a host out-of-memory incident the log kept moving while nothing completed. During the quiet-hours pause the log is legitimately silent. Two things are normal and shouldn't trigger a restart:
    - the 2–3 minute NFS start-up scan, during which the process is in state D;
    - a finished year that looks idle.
18. **Monitor with line counts and `timeout`, never a recursive `find` over NFS.** An NFS stall once hung a `find`, and cron piled up copies of it. `tools/pull_status.sh` prints one line: done/listed, the current cycle, log age, tmp backlog and the process count.
19. **Notify without depending on an AI CLI.** Send Slack through a webhook or bot token and keep an outbox log. If you fall back to an LLM CLI, the status report breaks whenever that CLI does.

## 6. Files on disk

20. **Sweep `tmp/` after every cycle.** The SCP writes `tmp/<uuid>.dcm` and moves files into place afterwards. Killed cycles leave files behind: 426 after one evening of restarts. `tools/reorganize_tmp.py` only touches files older than 15 minutes, leaves truncated files in tmp, and never overwrites an existing destination.
21. **Name files by SOPInstanceUID.** `InstanceNumber` is not unique across series: with a study-level layout it silently overwrites files. Use the layout `PatientID/StudyInstanceUID/SeriesInstanceUID/SOPInstanceUID.dcm`.
22. **Keep heavy post-processing out of the retrieval process.** An inline MP4 conversion re-scanned 500,000 files for 2 hours and blocked C-MOVE. Run conversion as a separate watcher.
23. **Make state changes reversible.** Move `requests.completed` aside to a timestamped `.bak` rather than deleting it, keep `requests.whole`, and never edit a running shell script in place: write a new file and `mv` it over the old one.

## Checklist before starting a pull

- [ ] The master list has been checked against an independent count (rule 3).
- [ ] No other pipeline uses the local port. Its stop flag is set and every launcher honours it (rules 5–6).
- [ ] The config's `elements_batch_file` points to the pending file, and the layout ends in SOPInstanceUID (rules 8, 21).
- [ ] `cmove_loop.sh` runs in tmux with `OUT`, `CONFIG`, `MASTER`, `PENDING`, `PORT` and the window set (rules 12–15).
- [ ] Status comes from `pull_status.sh`, and `verify_on_disk.py` and `reorganize_tmp.py` run after cycles (rules 10, 18, 20).
- [ ] Someone knows how to stop it: `touch $OUT/STOP`.
