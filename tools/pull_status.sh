#!/bin/bash
# One-line status of a long pull, cheap enough for cron, Slack or a status line.
# Uses line counts and the log tail only (a recursive find over NFS has hung monitoring before).
#   OUT=/data/angio_2026 MASTER=/data/angio_2026/master.csv bash tools/pull_status.sh
set -u
: "${OUT:?}" "${MASTER:?}"
LOG=${LOG:-$OUT/logs/cmove.log}
t() { timeout 10 "$@" 2>/dev/null; }
listed=$(( $(t wc -l < "$MASTER" || echo 1) - 1 ))
done_n=$(t wc -l < "$OUT/done_studies.txt" || echo 0)
cycle=$(t tail -c 4000 "$LOG" | tr '\r' '\n' | grep -oE '[0-9]+/[0-9]+ \[[^]]*\]' | tail -1)
age=$(( $(date +%s) - $(t stat -c %Y "$LOG" || date +%s) ))
tmp=$(t ls "$OUT/tmp" | wc -l)
alive=$(pgrep -fc "$(basename "${CONFIG:-.yml}" | sed 's/\./[.]/g') -o c-move" || true)
stop=""; [ -e "$OUT/STOP" ] && stop=" STOP-flag"
echo "done ${done_n}/${listed} | cycle ${cycle:-idle} | log ${age}s old | tmp ${tmp} files | c-move procs ${alive}${stop}"
