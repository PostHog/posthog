#!/bin/sh
set -eu
cd "$(dirname "$0")/.."

cargo_home=${CARGO_HOME:-${HOME:+$HOME/.cargo}}
if [ -n "$cargo_home" ] && { [ -x "$cargo_home/bin/rustup" ] || ! command -v cargo >/dev/null 2>&1; }; then
    export PATH="$cargo_home/bin:$PATH"
fi
if ! command -v cargo >/dev/null 2>&1; then
    printf '%s\n' 'Cargo is required to run the checks. Install the Rust toolchain or add Cargo to PATH.' >&2
    exit 127
fi

cargo fmt --all -- --check
cargo clippy --locked --workspace --all-targets --features hogs-render/ui-tests --no-deps -- -D warnings
cargo test --locked --workspace --features hogs-render/ui-tests
