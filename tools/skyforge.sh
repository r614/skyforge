#!/bin/sh
set -eu
directory=pinned
export RUSTUP_TOOLCHAIN=nightly-2026-09-28
if [ "${1-}" = --stable-native ]; then
    shift
    directory=stable
    unset RUSTC_BOOTSTRAP
    export RUSTUP_TOOLCHAIN=1.100.1 SKYFORGE_NATIVE_SCHEDULE=1
fi
install=$(CDPATH='' cd -- "$(dirname -- "$0")/../target/$directory" && pwd) || exit 1
if [ ! -s "$install/sysroot" ]; then
    echo "Missing $install/sysroot. Run the matching rustc.py setup command." >&2
    exit 1
fi
root=$(cat "$install/sysroot")
for program in "$root/bin/cargo" "$install/release/skyforge-rustc" "$install/release/cargo-skyforge"; do
    if [ ! -x "$program" ]; then
        echo "Missing $program. Rerun setup." >&2
        exit 1
    fi
done
export PATH="$root/bin:$install/release:$PATH"
export CARGO="$root/bin/cargo" RUSTC="$install/release/skyforge-rustc" SKYFORGE_PHASE_LINK=1
case "$(uname -s)" in
    Darwin) export DYLD_LIBRARY_PATH="$root/lib${DYLD_LIBRARY_PATH:+:$DYLD_LIBRARY_PATH}" ;;
    *) export LD_LIBRARY_PATH="$root/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" ;;
esac
if [ "$directory" = pinned ] && [ -z "${SKYFORGE_SEMANTIC_DIR+x}" ]; then
    common=$(git rev-parse --path-format=absolute --git-common-dir 2>/dev/null) || common="$PWD/target"
    export SKYFORGE_SEMANTIC_DIR="$common/skyforge/semantic"
fi
if [ "${1-}" = cargo ]; then
    shift
    exec "$CARGO" "$@"
fi
exec "$install/release/cargo-skyforge" skyforge "$@"
