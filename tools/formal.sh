#!/usr/bin/env bash
# Copyright (c) 2026 The MemScheduler authors
#
# Runs every task of every SBY file in verif/formal/, each in its
# own work directory under build/formal/, and prints one line per task.
# Exits non-zero if any task does not pass.
#
# Tasks named deep_* are deeper runs of a bounded check, too slow for the Full
# tier: they run only with FORMAL_DEEP=1 (sign-off), and are otherwise listed
# as skipped; the result of an earlier deep run is kept.
#
#   tools/formal.sh                 all SBY files
#   tools/formal.sh msch_fifo       only verif/formal/msch_fifo.sby
#   FORMAL_DEEP=1 tools/formal.sh   including the deep_* tasks

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
[ -n "${MSCH_TOOLCHAIN:-}" ] || { echo "formal: run 'source tools/env.sh' first" >&2; exit 2; }

out=build/formal
mkdir -p "$out"
if [ $# -eq 0 ]; then
    set -- $(basename -s .sby verif/formal/*.sby)
fi

failed=0
for job in "$@"; do
    sby_file="verif/formal/$job.sby"
    [ -f "$sby_file" ] || { echo "formal: no $sby_file" >&2; exit 2; }
    for task in $(sby --dumptasks "$sby_file"); do
        dir="$out/${job}_$task"
        if [[ "$task" == deep_* && "${FORMAL_DEEP:-0}" != 1 ]]; then
            printf '%-4s  %-28s %5s  %s\n' SKIP "$job $task" "" "FORMAL_DEEP=1 runs it"
            continue
        fi
        start=$SECONDS
        if sby -f -d "$dir" "$sby_file" "$task" > /dev/null 2>&1; then
            result=PASS
        else
            result=FAIL
            failed=1
        fi
        printf '%-4s  %-28s %4ds  %s\n' "$result" "$job $task" $((SECONDS - start)) "$dir/logfile.txt"
    done
done
exit "$failed"
