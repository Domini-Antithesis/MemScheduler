# Copyright (c) 2026 The MemScheduler authors
#
# Project environment. Source it from the repository root in WSL:
#
#     source tools/env.sh
#
# Puts the project's Python environment and pinned toolchain first on PATH and
# keeps caches inside .cache/. It changes nothing outside
# the current shell.

MSCH_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export MSCH_ROOT

_msch_lock_value() {
    sed -n "s/^$1=//p" "$MSCH_ROOT/tools/toolchain.lock"
}
MSCH_TOOLCHAIN="$MSCH_ROOT/.cache/toolchain/oss-cad-suite-$(_msch_lock_value OSS_CAD_SUITE_DATE)"
unset -f _msch_lock_value
export MSCH_TOOLCHAIN

# Tools first: the project's Python environment, then the pinned toolchain.
case ":$PATH:" in
    *":$MSCH_TOOLCHAIN/bin:"*) ;;
    *) export PATH="$MSCH_ROOT/.venv/bin:$MSCH_TOOLCHAIN/bin:$PATH" ;;
esac
export VIRTUAL_ENV="$MSCH_ROOT/.venv"

# Caches stay inside the project. Temporary files stay in the system's /tmp:
# a Windows drive (/mnt/d) cannot hold the deleted-but-open files that tools
# such as pytest use, and the system cleans /tmp itself.
# Python bytecode is not redirected: it already lands in __pycache__ folders
# inside the project (ignored by Git), and a redirect would also move the
# system library's precompiled bytecode onto the slow Windows drive, which
# made every Python start several seconds slower.
export XDG_CACHE_HOME="$MSCH_ROOT/.cache/xdg"
export PIP_CACHE_DIR="$MSCH_ROOT/.cache/pip"
unset PYTHONPYCACHEPREFIX
mkdir -p "$XDG_CACHE_HOME" "$PIP_CACHE_DIR"

# No update checks, no telemetry, no packages from the user's home folder.
export PIP_DISABLE_PIP_VERSION_CHECK=1
export PIP_NO_INPUT=1
export PYTHONNOUSERSITE=1
export DO_NOT_TRACK=1
