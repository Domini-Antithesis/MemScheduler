#!/usr/bin/env bash
# Copyright (c) 2026 The MemScheduler authors
#
# Builds the contained development environment, inside WSL:
#   1. the pinned OSS CAD Suite, verified by SHA-256, in .cache/toolchain/
#   2. the Python environment in .venv/, installed from the hash-locked
#      requirements/dev.txt, wheels only
# Safe to re-run: finished steps are skipped. Nothing is written outside the
# project folder. Network access: github.com (toolchain) and pypi.org (Python).

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

die() { echo "setup: error: $*" >&2; exit 1; }
say() { echo "setup: $*"; }

[ "$(uname -s)" = "Linux" ] || die "run this inside WSL (Linux), not on Windows"
for tool in curl sha256sum tar python3 g++ make; do
    command -v "$tool" >/dev/null || die "missing system tool '$tool'"
done
python3 -c 'import ensurepip' 2>/dev/null \
    || die "Python cannot create virtual environments: run 'sudo apt install python3.12-venv' once"

lock_value() {
    local value
    value="$(sed -n "s/^$1=//p" tools/toolchain.lock)"
    [ -n "$value" ] || die "tools/toolchain.lock has no $1"
    printf '%s' "$value"
}

# --- 1. Toolchain ----------------------------------------------------------
date_tag="$(lock_value OSS_CAD_SUITE_DATE)"
url="$(lock_value OSS_CAD_SUITE_URL)"
sha="$(lock_value OSS_CAD_SUITE_SHA256)"
archive=".cache/downloads/$(basename "$url")"
dest=".cache/toolchain/oss-cad-suite-$date_tag"
marker="$dest/.msch-verified-sha256"

if [ -f "$marker" ] && [ "$(cat "$marker")" = "$sha" ]; then
    say "toolchain $date_tag already installed"
else
    mkdir -p .cache/downloads .cache/toolchain
    if [ ! -f "$archive" ] || ! echo "$sha  $archive" | sha256sum --check --status; then
        say "downloading $(basename "$url")"
        rm -f "$archive.part"
        curl --fail --location --proto '=https' --tlsv1.2 --retry 3 \
             --output "$archive.part" "$url"
        mv "$archive.part" "$archive"
    fi
    say "verifying SHA-256"
    echo "$sha  $archive" | sha256sum --check --status \
        || { rm -f "$archive"; die "checksum mismatch for $archive: deleted, not installed"; }

    # Extract in place: renaming a large directory on a Windows drive (/mnt/d)
    # can fail while Windows still scans the new files. The marker, written
    # last, is what makes an installation complete; without it, the next run
    # starts again from an empty directory.
    say "extracting to $dest"
    rm -rf "$dest"
    mkdir -p "$dest"
    tar -xzf "$archive" -C "$dest" --strip-components=1 oss-cad-suite/
    [ -x "$dest/bin/verilator" ] || die "unexpected archive layout: no bin/verilator"
    printf '%s' "$sha" > "$marker"
fi

# --- 2. Python environment ---------------------------------------------------
[ -f requirements/dev.txt ] || die "requirements/dev.txt is missing (create it with tools/lock_requirements.py)"
if [ ! -x .venv/bin/python ]; then
    say "creating .venv"
    python3 -m venv .venv
fi

# shellcheck source=tools/env.sh
source tools/env.sh
say "installing locked Python packages"
python -m pip install --quiet --require-hashes --only-binary :all: --no-deps \
    -r requirements/dev.txt
python -m pip check

# --- 3. Report -----------------------------------------------------------------
say "environment ready:"
echo "  verilator  $(verilator --version)"
echo "  yosys      $(yosys -V)"
echo "  python     $(python --version 2>&1)"
echo "  cocotb     $(python -c 'import cocotb; print(cocotb.__version__)')"
echo "Use it with:  source tools/env.sh"
