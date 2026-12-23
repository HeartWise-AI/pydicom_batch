#!/bin/bash
# Supervisor for a long C-MOVE pull: run main.py in capped cycles, resuming from tools/make_pending.py.
# Practices it encodes (docs/long-running-pulls.md): one pull per local port, 3 h cycles (pynetdicom memory growth),
# resume outside the library, start cycles only inside the PACS window, back off after crashes, stop on a stop flag,
# stop when a full cycle gains nothing (studies the archive never delivers), never more than one copy of itself.
#
# Settings come from the environment; run it in tmux:
#   OUT=/data/angio_2026 CONFIG=/data/angio_2026/pull.yml MASTER=/data/angio_2026/master.csv \
#   PENDING=/data/angio_2026/pending.csv PORT=4000 tmux new-session -d -s xa_pull "bash tools/cmove_loop.sh >> /data/angio_2026/logs/loop.log 2>&1"
# CONFIG must set c-move elements_batch_file to $PENDING. Create $OUT/STOP to end the loop after the current cycle.
set -u
: "${OUT:?}" "${CONFIG:?}" "${MASTER:?}" "${PENDING:?}"
PORT=${PORT:-4000}                      # local storage SCP port, shared with any other pull using the same AE
CYCLE=${CYCLE:-10800}                   # seconds per cycle
WINDOW_START=${WINDOW_START:-1700}      # HHMM, PACS-friendly window start (set both to 0000 to run 24/7)
WINDOW_END=${WINDOW_END:-0730}          # HHMM, window end (may be earlier than start: crosses midnight)
WINDOW_TZ=${WINDOW_TZ:-America/Toronto}
PY=${PY:-$(command -v python3)}         # use an absolute interpreter path when cron starts this
REPO=$(cd "$(dirname "$0")/.." && pwd)
LOG=${LOG:-$OUT/logs/cmove.log}
mkdir -p "$(dirname "$LOG")"
log() { echo "[cmove-loop] $(TZ=$WINDOW_TZ date '+%F %T %Z') $*"; }

exec 9> "$OUT/.cmove_loop.lock"
flock -n 9 || { log "another loop already holds $OUT/.cmove_loop.lock - exiting"; exit 0; }

in_window() {
  [ "$WINDOW_START" = "$WINDOW_END" ] && return 0
  local h=$((10#$(TZ=$WINDOW_TZ date +%H%M))) s=$((10#$WINDOW_START)) e=$((10#$WINDOW_END))
  if [ $s -lt $e ]; then [ $h -ge $s ] && [ $h -lt $e ]; else [ $h -ge $s ] || [ $h -lt $e ]; fi
}
# Listening socket on $PORT? Reads /proc/net/tcp{,6}, so it works in containers without ss/fuser/lsof.
port_busy() { local hex; hex=$(printf ':%04X ' "$PORT"); cat /proc/net/tcp /proc/net/tcp6 2>/dev/null | awk -v p="$hex" 'index($2 " ", p) && $4 == "0A" {f=1} END {exit !f}'; }
done_n() { [ -f "$OUT/done_studies.txt" ] && wc -l < "$OUT/done_studies.txt" || echo 0; }
# Self-excluding pattern: '[.]' keeps pgrep/pkill from matching the shell that runs them.
pat="$(basename "$CONFIG" | sed 's/\./[.]/g') -o c-move"
pending() { "$PY" "$REPO/tools/make_pending.py" --out-dir "$OUT" --master "$MASTER" --pending "$PENDING"; }

cd "$REPO" || exit 1
while pgrep -f "$pat" >/dev/null; do log "a cycle is still running - waiting"; sleep 60; done
crashes=0
while true; do
  [ -e "$OUT/STOP" ] && { log "STOP flag present - exiting"; break; }
  in_window || { sleep 300; continue; }
  pending || { log "nothing pending - done"; break; }
  # If requests.failed exists, main.py retries ONLY those requests and ignores the pending batch file,
  # so the loop would spin on a few failed studies and stop after 3 quick cycles. Archive it: its
  # studies are not in done_studies.txt, so they stay pending and normal cycles retry them.
  if [ -f "$OUT/requests.failed" ]; then
    mkdir -p "$OUT/logs/failed_archive"
    mv "$OUT/requests.failed" "$OUT/logs/failed_archive/requests.failed.$(date +%Y%m%d_%H%M%S)"
    log "archived requests.failed (its studies stay pending)"
  fi
  port_busy && { log "port $PORT is busy (another pull?) - waiting"; sleep 300; continue; }
  before=$(done_n); t0=$(date +%s)
  timeout -k 30 "$CYCLE" "$PY" -u main.py -c "$CONFIG" -o c-move >> "$LOG" 2>&1; rc=$?
  pkill -f "$pat" 2>/dev/null; sleep 2
  # A killed cycle leaves received files in tmp/. No writer is running now, so sweep them all into place
  # before make_pending checks the disk; otherwise their studies look done with no files.
  [ -d "$OUT/tmp" ] && "$PY" "$REPO/tools/reorganize_tmp.py" --out-dir "$OUT" --min-age 0 >> "$LOG" 2>&1
  pending >/dev/null; gained=$(( $(done_n) - before )); dur=$(( $(date +%s) - t0 ))
  log "cycle rc=$rc ${dur}s gained=$gained done=$(done_n)"
  if [ $rc -ne 124 ] && [ $dur -lt 600 ]; then
    crashes=$((crashes + 1)); [ $crashes -ge 3 ] && { log "3 quick crashes in a row - exiting"; break; }
    sleep 60; continue
  fi
  crashes=0
  [ $rc -ne 124 ] && [ $gained -eq 0 ] && { log "a full cycle gained nothing - the rest look unretrievable; exiting"; break; }
  sleep 15
done
