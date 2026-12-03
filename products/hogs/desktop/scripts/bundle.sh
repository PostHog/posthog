#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
case "$(uname -s)" in
    Darwin) ;;
    *) echo 'The Hogs app bundle requires macOS.' >&2; exit 1 ;;
esac
[ ! -x "${HOME}/.cargo/bin/cargo" ] || PATH="${HOME}/.cargo/bin:$PATH"
export PATH
profile=${HOGS_BUILD_PROFILE:-release}
target=${CARGO_TARGET_DIR:-target}
app=${HOGS_BUNDLE_PATH:-$PWD/.local/Hogs.app}
cargo build --locked -p hogs --profile "$profile" "$@"
[ "$profile" != dev ] || profile=debug
mkdir -p "$app/Contents/MacOS"
cp apps/hogs/Info.plist "$app/Contents/Info.plist"
cp "$target/$profile/hogs" "$app/Contents/MacOS/hogs"
printf '%s\n' "$app"
