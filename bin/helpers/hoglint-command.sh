#!/bin/sh
# Functions that find the hoglint the git hooks run, and that warm the pre-push hook's merge base in
# the background. POSIX sh; sourced by the husky hooks. posthog_find_hoglint needs
# bin/helpers/worktree-borrow.sh sourced first, for posthog_main_repo. Sourcing has no side effects,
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

# Stop process $1 when it runs longer than $2 seconds: TERM at the deadline, and KILL five seconds
# later, so a run that hangs while it shuts down cannot hold its caller. POSIX sh has no `timeout`,
# and macOS ships none. The watchdog creates file $3 when it fires, which tells a timeout from a
# crash, and stops its own sleep when the run ends first. Its output goes to /dev/null, because a
# harness that reads the hook's output waits for every process that holds it open. Sets
# hoglint_watchdog to its pid, which the caller kills when the run ends.
posthog_hoglint_watchdog() {
    (
        trap 'kill "$_ph_sleep" 2>/dev/null; exit 0' TERM
        sleep "$2" &
        _ph_sleep=$!
        wait "$_ph_sleep" || exit 0
        touch "$3"
        kill "$1" 2>/dev/null || exit 0
        sleep 5 &
        _ph_sleep=$!
        wait "$_ph_sleep" || exit 0
        kill -9 "$1" 2>/dev/null
    ) </dev/null >/dev/null 2>&1 &
    hoglint_watchdog=$!
}

# The pre-push hook compares a branch with its merge base with origin/master, a master commit this
# machine may never have judged, and that scan is most of a first push's wait. So after a checkout,
# merge, rebase or commit, a background warm runs `compare --base <merge base> --head <merge base>`,
# which stores the merge base's summary where the later compare reads it. A done marker and a mkdir
# lock under hoglint's cache keep it to one warm per merge base and hoglint version per machine.

# Set _ph_warm_dir, _ph_warm_lock and _ph_warm_done for merge base $1 and hoglint version $2.
posthog_hoglint_warm_paths() {
    _ph_warm_dir="${XDG_CACHE_HOME:-$HOME/.cache}/hoglint/warm"
    _ph_warm_lock="$_ph_warm_dir/$1-$2.lock"
    _ph_warm_done="$_ph_warm_dir/$1-$2.done"
}

# Succeed when a live warm holds the lock $1. The warm writes its pid right after it takes the lock,
# so a lock with no pid counts as live for its first minute.
posthog_hoglint_warm_lock_live() {
    [ -d "$1" ] || return 1
    _ph_warm_pid=""
    [ -f "$1/pid" ] && read -r _ph_warm_pid <"$1/pid"
    if [ -n "$_ph_warm_pid" ]; then
        kill -0 "$_ph_warm_pid" 2>/dev/null
        return
    fi
    [ -z "$(find "$1" -prune -mmin +1 2>/dev/null)" ]
}

# Take the lock $1, taking over a stale one. The rename lets only one of two warms that both found
# the lock stale remove it.
posthog_hoglint_warm_take_lock() {
    mkdir "$1" 2>/dev/null && return 0
    posthog_hoglint_warm_lock_live "$1" && return 1
    mv "$1" "$1.stale.$$" 2>/dev/null || return 1
    rm -rf "$1.stale.$$"
    mkdir "$1" 2>/dev/null
}

# The detached warm, started by posthog_hoglint_warm in the checkout's root with the trigger ($1)
# and the developer's POSTHOG_TELEMETRY_OPT_OUT ($2). Its git reads and its hoglint lookup run here
# and not in the hook, because git waits for the hook, and each `hoglint --version` starts Python.
# Only an exit the pre-push hook counts as judged (0, 1 or 2) marks the merge base done, so after a
# crash or a timeout the next trigger tries again.
posthog_hoglint_warm_run() {
    # Fully qualified, because git resolves a tag named origin/master before the remote branch.
    _ph_base="$(git merge-base refs/remotes/origin/master HEAD 2>/dev/null || true)"
    [ -n "$_ph_base" ] || return 0
    _ph_pin="$(posthog_hoglint_pin HEAD:uv.lock)"
    [ -n "$_ph_pin" ] || return 0
    posthog_hoglint_warm_paths "$_ph_base" "$_ph_pin"
    [ -f "$_ph_warm_done" ] && return 0
    mkdir -p "$_ph_warm_dir" 2>/dev/null || return 0
    posthog_hoglint_warm_take_lock "$_ph_warm_lock" || return 0
    echo "$$" >"$_ph_warm_lock/pid"
    posthog_find_hoglint "$PWD" "$_ph_pin"
    if [ -z "$hoglint_bin" ]; then
        rm -rf "$_ph_warm_lock"
        return 0
    fi
    _ph_json="$_ph_warm_lock/compare.json"
    _ph_started_ns="$("$hoglint_python" -I -S -c 'import time; print(time.time_ns())' 2>/dev/null || true)"
    _ph_status=0
    "$hoglint_bin" compare --base "$_ph_base" --head "$_ph_base" --json-out "$_ph_json" </dev/null &
    _ph_pid=$!
    posthog_hoglint_watchdog "$_ph_pid" 300 "$_ph_json.timeout"
    wait "$_ph_pid" || _ph_status=$?
    kill "$hoglint_watchdog" 2>/dev/null || true
    if [ -f "$_ph_json.timeout" ]; then
        "$hoglint_python" .github/scripts/hoglint_hook_telemetry.py --hook "warm-$1" --could-not-run timeout --telemetry-opt-out "$2" </dev/null || true
    else
        case "$_ph_status" in
            0 | 1 | 2)
                : >"$_ph_warm_done"
                find "$_ph_warm_dir" -type f -name '*.done' -mtime +14 -exec rm -f {} + 2>/dev/null
                ;;
        esac
        "$hoglint_python" .github/scripts/hoglint_hook_telemetry.py "$_ph_json" --hook "warm-$1" --status "$_ph_status" --base "$_ph_base" --head "$_ph_base" --started-ns "$_ph_started_ns" --telemetry-opt-out "$2" </dev/null || true
    fi
    rm -rf "$_ph_warm_lock"
}

# Start a warm of HEAD's merge base with origin/master and return at once, with no output. $1 names
# the trigger (post-checkout, post-merge, post-rewrite or post-commit), and $2 is the hook's
# directory. A rebase or merge in progress starts none, because post-rewrite and post-merge run at
# its end. The warm gets no terminal and no pipe of git's, so git never waits on it, and `nohup`
# keeps it alive when the terminal closes, because macOS has no `setsid`.
posthog_hoglint_warm() {
    [ "${HOGLINT_WARM_DISABLED:-}" = "1" ] && return 0
    [ "${HOGLINT_PRE_PUSH_DISABLED:-}" = "1" ] && return 0
    [ -n "${CI:-}" ] && return 0
    _ph_git="$(git rev-parse --git-dir --show-toplevel 2>/dev/null)" || return 0
    { read -r _ph_git_dir; read -r _ph_root; } <<EOF
$_ph_git
EOF
    for _ph_marker in rebase-merge rebase-apply MERGE_HEAD; do
        [ -e "$_ph_git_dir/$_ph_marker" ] && return 0
    done
    (cd "$_ph_root" && exec nohup nice -n 19 sh -c \
        '. "$1/worktree-borrow.sh" && . "$1/hoglint-command.sh" && shift && posthog_hoglint_warm_run "$@"' sh \
        "$2/../bin/helpers" "$1" "${POSTHOG_TELEMETRY_OPT_OUT:-}") </dev/null >/dev/null 2>&1 &
    return 0
}

# Wait for a warm of merge base $1 and hoglint version $2 to end, at most $3 seconds, and set
# hoglint_warm_waited to the seconds waited. A compare started while the warm runs would scan the
# same base a second time. Prints one line when it waits.
posthog_hoglint_warm_wait() {
    hoglint_warm_waited=0
    posthog_hoglint_warm_paths "$1" "$2"
    posthog_hoglint_warm_lock_live "$_ph_warm_lock" || return 0
    echo "pre-push: waiting for hoglint's background check of the merge base"
    while [ "$hoglint_warm_waited" -lt "$3" ] && posthog_hoglint_warm_lock_live "$_ph_warm_lock"; do
        sleep 1
        hoglint_warm_waited=$((hoglint_warm_waited + 1))
    done
    return 0
}
