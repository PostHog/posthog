#!/bin/sh
# Functions that find the hoglint the git hooks run. POSIX sh; sourced by the husky hooks after
# bin/helpers/worktree-borrow.sh, whose posthog_main_repo they use. Sourcing has no side effects,
# and nothing here exits or sets -e, because it runs inside the hook's shell.

# Echo the hoglint version that the uv.lock in the git object $1 pins (`:uv.lock` for the index,
# `<sha>:uv.lock` for a commit), or nothing when git cannot read it or it pins no hoglint. Keys may
# be indented, as TOML allows.
posthog_hoglint_pin() {
    git show "$1" 2>/dev/null | awk '
        /^[[:space:]]*\[\[package\]\]/ { in_hoglint = 0 }
        /^[[:space:]]*name[[:space:]]*=[[:space:]]*"hoglint"[[:space:]]*$/ { in_hoglint = 1; next }
        in_hoglint && /^[[:space:]]*version[[:space:]]*=/ { sub(/^[^"]*"/, ""); sub(/".*$/, ""); print; exit }'
    return 0
}

# Set hoglint_bin to the first hoglint at version $2: in the venvs of the checkout at $1 (the flox
# venv, `.venv`, `env`), then in the main clone's, then on PATH. The flags a hook passes change
# between versions, so a hoglint at another version is never run: an older one stops on flags it
# does not know, which reads as a blocking finding. A linked worktree whose uv.lock differs from
# the main clone's in other packages can still run the main clone's hoglint this way. When no
# hoglint is at $2, hoglint_bin is empty, and hoglint_other and hoglint_other_version name the first
# hoglint found, or are empty when none is installed. hoglint_python is the interpreter next to the
# hoglint found, or python3 when there is none, never a path relative to the checkout.
posthog_find_hoglint() {
    hoglint_bin=""
    hoglint_other=""
    hoglint_other_version=""
    hoglint_python=python3
    [ -n "$2" ] || return 0
    _ph_main="$(posthog_main_repo "$1")"
    [ -n "$_ph_main" ] || _ph_main="$1"
    for _ph_candidate in \
        "$1/.flox/cache/venv/bin/hoglint" "$1/.venv/bin/hoglint" "$1/env/bin/hoglint" \
        "$_ph_main/.flox/cache/venv/bin/hoglint" "$_ph_main/.venv/bin/hoglint" "$_ph_main/env/bin/hoglint" \
        "$(command -v hoglint 2>/dev/null || true)"; do
        if [ -z "$_ph_candidate" ] || [ ! -x "$_ph_candidate" ]; then
            continue
        fi
        _ph_version="$("$_ph_candidate" --version 2>/dev/null | awk '{ print $2; exit }')"
        if [ "$_ph_version" = "$2" ]; then
            hoglint_bin="$_ph_candidate"
            break
        fi
        if [ -z "$hoglint_other" ]; then
            hoglint_other="$_ph_candidate"
            hoglint_other_version="${_ph_version:-unknown}"
        fi
    done
    hoglint_python=python3
    _ph_found="${hoglint_bin:-$hoglint_other}"
    if [ -n "$_ph_found" ] && [ -x "$(dirname "$_ph_found")/python" ]; then
        hoglint_python="$(dirname "$_ph_found")/python"
    fi
    return 0
}
