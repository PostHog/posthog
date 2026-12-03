#!/bin/sh
# Run the native desktop against the Hogs API in this PostHog checkout.
set -eu
[ ! -x "${HOME}/.cargo/bin/rustup" ] || PATH="${HOME}/.cargo/bin:$PATH"
export PATH
cd "$(dirname "$0")/.."
dev_dir="$PWD/.local/hogs-dev"
if [ ! -d "$dev_dir" ] && [ -d "$PWD/../../meep/desktop/.local/meep-dev" ]; then
    dev_dir="$PWD/../../meep/desktop/.local/meep-dev"
fi
export HOGS_DEV_DIR="${HOGS_DEV_DIR:-${MEEP_DEV_DIR:-$dev_dir}}"
export HOGS_POSTHOG_LOCAL=1
cargo build --locked --manifest-path ../domain/Cargo.toml --target-dir ../domain/target
case "${1:-}" in
    --hot) shift; exec sh scripts/dev.sh --local "$@" ;;
    "") exec cargo run --locked -p hogs -- --posthog local ;;
    *) echo 'Usage: sh scripts/local.sh [--hot]' >&2; exit 2 ;;
esac
