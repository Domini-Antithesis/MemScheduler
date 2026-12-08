#!/usr/bin/env bash
# Copyright (c) 2026 The MemScheduler authors
#
# Runs every task of every SBY file in verif/formal/, each in its
# own work directory under build/formal/, and prints one line per task.
# Exits non-zero if any task does not pass.
#
#   tools/formal.sh            all SBY files
#   tools/formal.sh msch_fifo  only verif/formal/msch_fifo.sby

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
