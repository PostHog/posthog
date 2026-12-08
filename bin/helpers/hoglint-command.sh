#!/bin/sh
# Functions that find the hoglint the git hooks run, and that warm the pre-push hook's merge base in
# the background. POSIX sh; sourced by the husky hooks after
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

# The pre-push hook runs `hoglint compare` against the merge base with origin/master, a master
# commit this machine may never have judged, and scanning it is most of a first push's wait. The
# warm runs `compare --base <merge base> --head <merge base>` in the background after a checkout,
# merge, rebase or commit, which stores the merge base's summary where that later compare reads
# it. One warm per merge base and hoglint version per machine: a done marker and a mkdir lock
# under hoglint's cache.

# Set _ph_warm_lock, _ph_warm_done and _ph_warm_log for merge base $1 and hoglint version $2.
posthog_hoglint_warm_paths() {
    _ph_warm_dir="${XDG_CACHE_HOME:-$HOME/.cache}/hoglint/warm"
    _ph_warm_lock="$_ph_warm_dir/$1-$2.lock"
    _ph_warm_done="$_ph_warm_dir/$1-$2.done"
    _ph_warm_log="$_ph_warm_dir/$1-$2.log"
}

# Succeed when a warm holds the lock $1: its pid is alive, or it has not written its pid yet. The
# spawner writes the pid right after mkdir, so a lock without one that is a minute old is stale.
posthog_hoglint_warm_lock_live() {
    [ -d "$1" ] || return 1
    _ph_warm_pid="$(cat "$1/pid" 2>/dev/null || true)"
    if [ -n "$_ph_warm_pid" ]; then
        kill -0 "$_ph_warm_pid" 2>/dev/null
        return
    fi
    [ -z "$(find "$1" -prune -mmin +1 2>/dev/null)" ]
}

# Take the lock $1, taking over a stale one. The rename lets only one of two hooks that both found
# the lock stale remove it.
posthog_hoglint_warm_take_lock() {
    mkdir "$1" 2>/dev/null && return 0
    posthog_hoglint_warm_lock_live "$1" && return 1
    mv "$1" "$1.stale.$$" 2>/dev/null || return 1
    rm -rf "$1.stale.$$"
    mkdir "$1" 2>/dev/null
}

# The detached warm itself, started by posthog_hoglint_warm through `sh -c` in the checkout's root.
# Arguments: the merge base, the hoglint version, the trigger for the event's `git_hook`, and the
# developer's POSTHOG_TELEMETRY_OPT_OUT. It looks for hoglint here and not in the hook, because each
# `hoglint --version` it tries starts Python, which git would wait for. The watchdog is the pre-push
# hook's, with a longer deadline, because nothing waits on this run. Only an exit the pre-push hook
# counts as judged (0, 1 or 2) marks the merge base done, so a crash or a timeout lets the next
# trigger try again.
posthog_hoglint_warm_run() {
    _ph_base="$1"
    posthog_hoglint_warm_paths "$_ph_base" "$2"
    _ph_hook="warm-$3"
    _ph_opt_out="$4"
    _ph_timeout=300
    posthog_find_hoglint "$PWD" "$2"
    if [ -z "$hoglint_bin" ]; then
        rm -rf "$_ph_warm_lock"
        return 0
    fi
    _ph_bin="$hoglint_bin"
    _ph_python="$hoglint_python"
    _ph_json="$_ph_warm_lock/compare.json"
    _ph_started_ns="$("$_ph_python" -I -S -c 'import time; print(time.time_ns())' 2>/dev/null || true)"
    _ph_status=0
    "$_ph_bin" compare --base "$_ph_base" --head "$_ph_base" --json-out "$_ph_json" </dev/null &
    _ph_pid=$!
    (
        trap 'kill "$_ph_sleep" 2>/dev/null; exit 0' TERM
        sleep "$_ph_timeout" &
        _ph_sleep=$!
        wait "$_ph_sleep" || exit 0
        touch "$_ph_json.timeout"
        kill "$_ph_pid" 2>/dev/null || exit 0
        sleep 5 &
        _ph_sleep=$!
        wait "$_ph_sleep" || exit 0
        kill -9 "$_ph_pid" 2>/dev/null
    ) </dev/null >/dev/null 2>&1 &
    _ph_watchdog=$!
    wait "$_ph_pid" || _ph_status=$?
    kill "$_ph_watchdog" 2>/dev/null || true
    if [ -f "$_ph_json.timeout" ]; then
        "$_ph_python" .github/scripts/hoglint_hook_telemetry.py --hook "$_ph_hook" --could-not-run timeout --telemetry-opt-out "$_ph_opt_out" </dev/null || true
    else
        case "$_ph_status" in
            0 | 1 | 2)
                : >"$_ph_warm_done"
                find "$_ph_warm_dir" -type f \( -name '*.done' -o -name '*.log' \) -mtime +14 -exec rm -f {} + 2>/dev/null
                ;;
        esac
        "$_ph_python" .github/scripts/hoglint_hook_telemetry.py "$_ph_json" --hook "$_ph_hook" --status "$_ph_status" --base "$_ph_base" --head "$_ph_base" --started-ns "$_ph_started_ns" --telemetry-opt-out "$_ph_opt_out" </dev/null || true
    fi
    rm -rf "$_ph_warm_lock"
}

# Start a warm of the merge base of HEAD with origin/master, and return at once with no output.
# $1 names the trigger (post-checkout, post-merge, post-rewrite or post-commit), and $2 is the
# hook's directory, which holds the path to this file. A rebase or merge in progress starts no
# warm, because post-rewrite and post-merge run at its end. The run gets no terminal and no pipe
# of git's, so git never waits on it; `nohup` keeps it alive when the terminal closes, and macOS
# has no `setsid`. The run looks for the hoglint the pre-push hook would find, and ends at once
# without one.
posthog_hoglint_warm() {
    [ "${HOGLINT_WARM_DISABLED:-}" = "1" ] && return 0
    [ "${HOGLINT_PRE_PUSH_DISABLED:-}" = "1" ] && return 0
    [ -n "${CI:-}" ] && return 0
    for _ph_marker in rebase-merge rebase-apply MERGE_HEAD; do
        [ -e "$(git rev-parse --git-path "$_ph_marker" 2>/dev/null)" ] && return 0
    done
    # Fully qualified, because git resolves a tag named origin/master before the remote branch.
    _ph_base="$(git merge-base refs/remotes/origin/master HEAD 2>/dev/null || true)"
    [ -n "$_ph_base" ] || return 0
    _ph_version="$(posthog_hoglint_pin HEAD:uv.lock)"
    [ -n "$_ph_version" ] || return 0
    posthog_hoglint_warm_paths "$_ph_base" "$_ph_version"
    [ -f "$_ph_warm_done" ] && return 0
    posthog_hoglint_warm_lock_live "$_ph_warm_lock" && return 0
    _ph_root="$(git rev-parse --show-toplevel 2>/dev/null || true)"
    [ -n "$_ph_root" ] || return 0
    mkdir -p "$_ph_warm_dir" 2>/dev/null || return 0
    posthog_hoglint_warm_take_lock "$_ph_warm_lock" || return 0
    (cd "$_ph_root" && exec nohup nice -n 19 sh -c \
        '. "$1/worktree-borrow.sh" && . "$1/hoglint-command.sh" && shift && posthog_hoglint_warm_run "$@"' sh \
        "$2/../bin/helpers" "$_ph_base" "$_ph_version" "$1" "${POSTHOG_TELEMETRY_OPT_OUT:-}") \
        </dev/null >"$_ph_warm_log" 2>&1 &
    echo "$!" >"$_ph_warm_lock/pid" 2>/dev/null || true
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
