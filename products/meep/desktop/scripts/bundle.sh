#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
case "$(uname -s)" in
    Darwin) ;;
    *) echo 'The Meep app bundle requires macOS.' >&2; exit 1 ;;
esac
[ ! -x "${HOME}/.cargo/bin/cargo" ] || PATH="${HOME}/.cargo/bin:$PATH"
export PATH
profile=${MEEP_BUILD_PROFILE:-release}
target=${CARGO_TARGET_DIR:-target}
app=${MEEP_BUNDLE_PATH:-$PWD/.local/Meep.app}
cargo build --locked -p meep --profile "$profile" "$@"
[ "$profile" != dev ] || profile=debug
mkdir -p "$app/Contents/MacOS"
cp apps/meep/Info.plist "$app/Contents/Info.plist"
cp "$target/$profile/meep" "$app/Contents/MacOS/meep"
printf '%s\n' "$app"
