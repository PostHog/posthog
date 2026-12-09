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
# hoglint found, or python3 when there is none, never a path relative to the checkout. With $3 set to
# no-path, a hoglint on PATH is never tried.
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
        "$([ "${3:-}" = no-path ] || command -v hoglint 2>/dev/null || true)"; do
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
# lock under hoglint's cache keep it to one warm per merge base and hoglint version per machine. Both
# are directories, because mkdir never follows a symlink that another process put at the path. A
# warm that dies without removing its lock leaves that merge base unwarmed on this machine, and the
# pre-push hook does not wait for a lock whose warm is gone. A branch that renames modules still
# scans the base at push, because the stored summary holds no couplings for the renamed modules.
#
# The warm runs inside bin/dev-sandbox, like the dev stack's services. It runs hoglint from a venv,
# which code inside the sandbox can write, and nobody starts it on purpose, so outside the sandbox it
# would hand a planted executable the developer's privileges on a plain checkout. Inside, hogli
# cannot read its telemetry settings, so the warm sends no event: it leaves an outcome file, and the
# pre-push event for that merge base carries it (.github/scripts/hoglint_hook_telemetry.py).

# Set _ph_warm_dir, _ph_warm_lock, _ph_warm_done and _ph_warm_outcome for merge base $1 and hoglint
# version $2. Fail for a version that is not a plain version: it names the files, so a uv.lock that
# pins a path could otherwise point them out of the cache.
posthog_hoglint_warm_paths() {
    _ph_warm_outcome=""
    case "$2" in '' | *[!0-9A-Za-z.+-]*) return 1 ;; esac
    _ph_warm_dir="${XDG_CACHE_HOME:-$HOME/.cache}/hoglint/warm"
    _ph_warm_lock="$_ph_warm_dir/$1-$2.lock"
    _ph_warm_done="$_ph_warm_dir/$1-$2.done"
    _ph_warm_outcome="$_ph_warm_dir/$1-$2.outcome"
}

# Succeed when the lock $1 may belong to a running warm. A warm ends within its 300 s deadline, so a
# lock older than six minutes is left over from one that died. Only its age is read: the lock sits
# where sandboxed code can write, so the pre-push hook opens nothing in it.
posthog_hoglint_warm_lock_live() {
    [ -d "$1" ] && [ -z "$(find "$1" -prune -mmin +6 2>/dev/null)" ]
}

# Record how the warm ended for the pre-push event: trigger $1, status $2 (hoglint's exit code,
# timeout or not_installed), started at $3 in epoch seconds. A new file renamed into place, so a
# pipe or a link someone put at the path is replaced, not written through.
posthog_hoglint_warm_outcome() {
    _ph_now="$(date +%s)"
    _ph_new="$(mktemp "$_ph_warm_dir/.outcome.XXXXXX")" || return 0
    printf '{"trigger": "%s", "status": "%s", "seconds": %s, "ended_at": %s}\n' \
        "$1" "$2" "$((_ph_now - $3))" "$_ph_now" >"$_ph_new" && mv -f "$_ph_new" "$_ph_warm_outcome"
}

# The detached warm, started by posthog_hoglint_warm inside bin/dev-sandbox, in the checkout's root,
# with the helpers' directory ($1) and the trigger ($2). Its git reads and its hoglint lookup run
# here and not in the hook, because git waits for the hook, and each `hoglint --version` starts
# Python. hoglint comes from the clone that holds these helpers, never from the checkout: a checkout
# of an untrusted branch must not run that branch's executables. Exit 0 or 1 marks the merge base
# done, and so does the deadline, because hoglint 0.3.6 leaves its base checkout behind when it is
# stopped, and a retry on every trigger would pile them up. Exit 2 does not: hoglint 0.3.6 exits 2
# when the base engine cannot run, which stores no summary, so the next trigger tries again.
posthog_hoglint_warm_run() {
    # Fully qualified, because git resolves a tag named origin/master before the remote branch.
    _ph_base="$(git merge-base refs/remotes/origin/master HEAD 2>/dev/null || true)"
    [ -n "$_ph_base" ] || return 0
    _ph_pin="$(posthog_hoglint_pin HEAD:uv.lock)"
    posthog_hoglint_warm_paths "$_ph_base" "$_ph_pin" || return 0
    [ -e "$_ph_warm_done" ] && return 0
    mkdir -p "$_ph_warm_dir" 2>/dev/null || return 0
    # One warm at a time per machine: a bisect or a script that checks out commit after commit would
    # otherwise start a full scan for each.
    for _ph_other in "$_ph_warm_dir"/*.lock; do
        posthog_hoglint_warm_lock_live "$_ph_other" && return 0
    done
    mkdir "$_ph_warm_lock" 2>/dev/null || return 0
    _ph_started="$(date +%s)"
    posthog_find_hoglint "$(cd "$1/../.." && pwd)" "$_ph_pin" no-path
    if [ -z "$hoglint_bin" ]; then
        posthog_hoglint_warm_outcome "$2" not_installed "$_ph_started"
        rm -rf "$_ph_warm_lock"
        return 0
    fi
    _ph_status=0
    "$hoglint_bin" compare --base "$_ph_base" --head "$_ph_base" </dev/null &
    _ph_pid=$!
    posthog_hoglint_watchdog "$_ph_pid" 300 "$_ph_warm_lock/timeout"
    wait "$_ph_pid" || _ph_status=$?
    kill "$hoglint_watchdog" 2>/dev/null || true
    [ -f "$_ph_warm_lock/timeout" ] && _ph_status=timeout
    case "$_ph_status" in 0 | 1 | timeout) mkdir "$_ph_warm_done" 2>/dev/null ;; esac
    posthog_hoglint_warm_outcome "$2" "$_ph_status" "$_ph_started"
    rm -rf "$_ph_warm_lock"
    find "$_ph_warm_dir" -mindepth 1 -maxdepth 1 -mtime +14 -exec rm -rf {} + 2>/dev/null
    return 0
}

# Start a warm of HEAD's merge base with origin/master and return at once, with no output. $1 names
# the trigger (post-checkout, post-merge, post-rewrite or post-commit), and $2 is the hook's
# directory. A checkout or commit inside a rebase, merge or bisect starts none. post-rewrite and
# post-merge start one at the end of theirs, and git still holds rebase-merge or MERGE_HEAD while
# they run, so they skip that check. The warm gets no terminal and no pipe of git's, so git never
# waits on it, and `nohup` keeps it alive when the terminal closes, because macOS has no `setsid`.
# git hands its hooks GIT_INDEX_FILE and GIT_DIR, among others, and the warm drops them: hoglint
# checks the base out with `git worktree add`, which would otherwise write that checkout into the
# developer's index.
#
# Nothing before the sandbox resolves a command through the developer's PATH, which starts with a
# venv that sandboxed code can write: git comes from git's own exec path, which git sets for its
# hooks, and the rest from the system directories. The function body is a subshell, so the pinned
# PATH never reaches the rest of the hook. The warm gets a new environment with only what git,
# bin/dev-sandbox and hoglint need, so no token the developer exported reaches the venv's code.
# SSH_AUTH_SOCK is among them because bin/dev-sandbox denies that socket only when it sees it, and
# removes it from the sandboxed command's environment. On
# macOS it starts only when the sandbox holds: the profile denies writes to bin/, which sandboxed code
# cannot change, so a warm that can open these helpers for appending was not confined and stops.
# Linux has no dev sandbox.
posthog_hoglint_warm() (
    [ "${HOGLINT_WARM_DISABLED:-}" = "1" ] && return 0
    [ "${HOGLINT_PRE_PUSH_DISABLED:-}" = "1" ] && return 0
    [ -n "${CI:-}" ] && return 0
    [ -x "$2/../bin/dev-sandbox" ] || return 0
    _ph_dev_path="$PATH"
    PATH="${GIT_EXEC_PATH:+$GIT_EXEC_PATH:}/usr/bin:/bin"
    _ph_git="$(git rev-parse --git-dir --show-toplevel 2>/dev/null)" || return 0
    { read -r _ph_git_dir; read -r _ph_root; } <<EOF
$_ph_git
EOF
    case "$1" in
        post-checkout | post-commit)
            for _ph_marker in rebase-merge rebase-apply MERGE_HEAD BISECT_LOG; do
                [ -e "$_ph_git_dir/$_ph_marker" ] && return 0
            done
            ;;
    esac
    # bin/dev-sandbox lets the sandbox read only the clone that holds it and that clone's main clone.
    # With an absolute core.hooksPath, a linked worktree elsewhere is neither, so its warm could read
    # nothing: there is none, and the next commit in the worktree, which runs its own hooks, starts it.
    [ "$(cd "$2/.." && pwd -P)" = "$(cd "$_ph_root" && pwd -P)" ] || return 0
    (
        # bin/dev-sandbox takes one command string, so the arguments travel in the environment.
        cd "$_ph_root" && exec /usr/bin/env -i HOME="$HOME" USER="${USER:-}" PATH="$_ph_dev_path" \
            TMPDIR="${TMPDIR:-/tmp}" LANG="${LANG:-en_US.UTF-8}" XDG_CACHE_HOME="${XDG_CACHE_HOME:-$HOME/.cache}" \
            SSH_AUTH_SOCK="${SSH_AUTH_SOCK:-}" \
            PH_WARM_HELPERS="$2/../bin/helpers" PH_WARM_TRIGGER="$1" \
            /usr/bin/nohup /usr/bin/nice -n 19 "$2/../bin/dev-sandbox" \
            '[ "$(/usr/bin/uname -s)" = Darwin ] && { : >>"$PH_WARM_HELPERS/hoglint-command.sh"; } 2>/dev/null && exit 0
            . "$PH_WARM_HELPERS/worktree-borrow.sh" && . "$PH_WARM_HELPERS/hoglint-command.sh" && posthog_hoglint_warm_run "$PH_WARM_HELPERS" "$PH_WARM_TRIGGER"'
    ) </dev/null >/dev/null 2>&1 &
    return 0
)

# Wait for a warm of merge base $1 and hoglint version $2 to end, at most $3 seconds by the clock. A
# compare started while the warm runs would scan the same base a second time. Prints one line when it
# waits. Sets hoglint_warm_waited to the seconds it waited, and _ph_warm_outcome to the warm's
# outcome file.
posthog_hoglint_warm_wait() {
    hoglint_warm_waited=0
    posthog_hoglint_warm_paths "$1" "$2" || return 0
    [ "${HOGLINT_WARM_DISABLED:-}" = "1" ] && return 0
    posthog_hoglint_warm_lock_live "$_ph_warm_lock" || return 0
    echo "pre-push: waiting for hoglint's background check of the merge base"
    _ph_since="$(date +%s)"
    while [ "$(date +%s)" -lt $((_ph_since + $3)) ] && posthog_hoglint_warm_lock_live "$_ph_warm_lock"; do
        sleep 1
    done
    hoglint_warm_waited=$(($(date +%s) - _ph_since))
    return 0
}
