#!/usr/bin/env bash
# PostHog flox on-activate hook
# Sourced (not executed) from manifest.toml — env vars persist into profile scripts.
#
# IMPORTANT: This script must NEVER use sudo. It runs automatically on every
# shell activation, so requiring elevated privileges would condition developers
# to blindly grant root access to code that changes without notice.

set -euo pipefail

# ── Colors & symbols ────────────────────────────────────────────────
readonly C_RESET=$'\033[0m'
readonly C_DIM=$'\033[2m'
readonly C_GREEN=$'\033[32m'
readonly C_YELLOW=$'\033[33m'
readonly C_RED=$'\033[31m'
readonly C_CYAN=$'\033[1;36m'
readonly C_ITALIC=$'\033[3m'
readonly C_BOLD=$'\033[1m'
readonly SPINNER_FRAMES=('⠋' '⠙' '⠹' '⠸' '⠼' '⠴' '⠦' '⠧' '⠇' '⠏')

_ACTIVATION_TMPFILES=()
_cleanup_tmpfiles() {
  for f in "${_ACTIVATION_TMPFILES[@]}"; do
    rm -f "$f" 2>/dev/null
  done
}
trap _cleanup_tmpfiles EXIT

_strip_ansi() {
  sed $'s/\x1b\\[[0-9;]*[a-zA-Z]//g' | tr -d '\r'
}

_save_failure_log() {
  local label="$1"
  local tmpfile="$2"
  local logdir="$FLOX_ENV_CACHE/activation-error-logs"
  local slug="${label// /-}"
  local logfile="$logdir/${slug}-$(date +%Y%m%d-%H%M%S).log"

  local log_saved=0
  # Best-effort: failures here must not abort the script under `set -euo pipefail`.
  if mkdir -p "$logdir" 2>/dev/null; then
    {
      echo "── ${label} (failed) ──"
      _strip_ansi < "$tmpfile"
      echo ""
    } 2>/dev/null > "$logfile" && log_saved=1 || true
  fi

  printf '    %b%s%b\n' "${C_DIM}" "$(tail -n 15 "$tmpfile" 2>/dev/null | _strip_ansi || true)" "${C_RESET}"
  if [[ "$log_saved" -eq 1 ]]; then
    printf '    %bFull log: %s%b\n' "${C_DIM}" "$logfile" "${C_RESET}"
  fi
}

# ── Step runner ─────────────────────────────────────────────────────
# Runs a command and shows its progress with wait_bg_step.
# Usage: run_step "Label" command [args...]
run_step() {
  local label="$1"
  shift

  local tmpfile
  tmpfile=$(mktemp)
  _ACTIVATION_TMPFILES+=("$tmpfile")

  local start_time
  start_time=$(date +%s)

  "$@" > "$tmpfile" 2>&1 &
  wait_bg_step "$label" $! "$start_time" "$tmpfile"
}

# Waits for a step running as a background process and reports its outcome.
# Usage: wait_bg_step "Label" <pid> <start_epoch> <logfile>
#   - Shows a braille spinner with elapsed time while the process runs.
#   - Below the spinner line, the last line of its log scrolls in-place.
#   - On completion, collapses to a single "✓ Label  Ns" or "✗ Label  Ns" line.
#   - Non-interactive: prints "... Label" while it runs, then the status line.
wait_bg_step() {
  local label="$1"
  local pid="$2"
  local start_time="$3"
  local tmpfile="$4"

  # A non-interactive shell starts background jobs with SIGINT ignored, so
  # Ctrl+C would otherwise leave the step running after activation exits.
  trap 'kill "$pid" 2>/dev/null; wait "$pid" 2>/dev/null || true; echo; exit 130' INT

  if [[ ! -t 1 ]]; then
    echo -ne "  ... ${label}"
  else
    local frame=0
    local had_output=false

    # Spinner loop
    while kill -0 "$pid" 2>/dev/null; do
      local elapsed=$(( $(date +%s) - start_time ))
      local ch="${SPINNER_FRAMES[$(( frame % ${#SPINNER_FRAMES[@]} ))]}"

      # Read last line of output
      local last_line=""
      if [[ -s "$tmpfile" ]]; then
        last_line=$(tail -n 1 "$tmpfile" 2>/dev/null)
        last_line="${last_line//$'\r'/}"
        last_line="${last_line:0:70}"
      fi

      # Redraw: clear previous output line if we had one
      if [[ "$had_output" == true ]]; then
        echo -ne "\033[A\033[2K"  # up one, clear line
      fi
      # Clear spinner line and redraw
      printf "\r\033[2K  ${C_YELLOW}%s${C_RESET} %-42s %3ds" "$ch" "$label" "$elapsed"

      # Show output preview below spinner
      if [[ -n "$last_line" ]]; then
        printf "\n\033[2K    ${C_DIM}%s${C_RESET}" "$last_line"
        had_output=true
      else
        had_output=false
      fi

      frame=$(( frame + 1 ))
      sleep 0.08
    done

    # Clear output preview line, then move back up to the spinner line
    if [[ "$had_output" == true ]]; then
      echo -ne "\r\033[2K\033[A"
    fi
  fi

  local exit_code=0
  wait "$pid" 2>/dev/null || exit_code=$?
  trap - INT
  local elapsed=$(( $(date +%s) - start_time ))

  # Final status line
  if [[ $exit_code -eq 0 ]]; then
    printf "\r\033[2K  ${C_GREEN}✓${C_RESET} %-42s %3ds\n" "$label" "$elapsed"
  else
    printf "\r\033[2K  ${C_RED}✗${C_RESET} %-42s %3ds\n" "$label" "$elapsed"
    # Save failure log and show last few lines of output on failure
    _save_failure_log "$label" "$tmpfile"
    return $exit_code
  fi
}

# Compute sha256 of a file. Portable across Linux (sha256sum) and macOS
# (shasum). Returns empty string when the file is missing or no hasher
# is available; safe to call inside `[[ ... ]]` under set -euo pipefail.
_sha256_file() {
  local file="$1"
  [[ -f "$file" ]] || return 0
  local result=""
  if command -v sha256sum >/dev/null 2>&1; then
    result=$(sha256sum "$file" 2>/dev/null | awk '{print $1}' || true)
  elif command -v shasum >/dev/null 2>&1; then
    result=$(shasum -a 256 "$file" 2>/dev/null | awk '{print $1}' || true)
  fi
  printf '%s' "$result"
}

# Read an AMI-bake stamp file, stripping whitespace. Returns empty
# string when the stamp is missing -- which is the expected case on
# laptops and on workspaces booted from a non-baked image. Callers
# treat empty as "no match" and fall back to running the full step.
_read_ami_stamp() {
  local file="$1"
  [[ -f "$file" ]] || return 0
  tr -d '[:space:]' < "$file" 2>/dev/null || true
}

# Inline step (instant, no spinner)
done_step() {
  local label="$1"
  printf "  ${C_GREEN}✓${C_RESET} %s\n" "$label"
}

warn_step() {
  local label="$1"
  printf "  ${C_YELLOW}⚠${C_RESET} %s\n" "$label"
}

# ── Interactive mode detection ────────────────────────────────────
# Skip all interactive prompts in non-interactive terminals or when running under PostHog Desktop (automated agent).
_interactive=false
if [[ -t 0 ]] && [[ -z "${POSTHOG_CODE:-}" ]]; then
  _interactive=true
fi

# ── Go toolchain isolation ─────────────────────────────────────────
# User shells often export GOROOT/GOCACHE for Homebrew, asdf, or other local Go
# installs. Keep flox builds on the pinned Go toolchain and in caches this repo
# owns so host Go upgrades cannot poison builds. Go keys both caches by toolchain
# and module version, so every worktree shares them.
unset GOROOT
export GOTOOLCHAIN=local
export GOPATH="$HOME/.cache/posthog/go"
export GOCACHE="$HOME/.cache/posthog/go-build"
export GOMODCACHE="$GOPATH/pkg/mod"
# Old per-checkout caches hold six-figure file counts, so delete them off the activation path.
# A shell opened before this change may still build from them, so wait until no go runs.
# Module caches made without -modcacherw are read-only.
for old_go_cache in "$FLOX_ENV_CACHE/go" "$FLOX_ENV_CACHE/go-build"; do
  if [[ -d "$old_go_cache" ]] && ! pgrep -x go >/dev/null 2>&1 && mv "$old_go_cache" "$old_go_cache.old" 2>/dev/null; then
    (chmod -R u+w "$old_go_cache.old"; rm -rf "$old_go_cache.old") >/dev/null 2>&1 &
    disown
  fi
done
# Go creates the module cache read-only by default, so `rm -rf` on the shared
# cache would need a chmod first.
export GOFLAGS=-modcacherw

# uv-managed venv location (mirrors the [profile] scripts; not in [vars], which
# can't expand $FLOX_ENV_CACHE). Used below for uv sync + the hogli symlink.
export UV_PROJECT_ENVIRONMENT="$FLOX_ENV_CACHE/venv"

# In `flox activate -- <cmd>` mode, Flox does not source [profile], so the uv venv
# is not on PATH. Add it here so non-interactive commands can find hogli and
# Python tooling.
if [[ "$_interactive" != true ]] && [[ ":$PATH:" != *":$UV_PROJECT_ENVIRONMENT/bin:"* ]]; then
  export PATH="$UV_PROJECT_ENVIRONMENT/bin:$PATH"
fi

# ── pnpm on the pinned Node ─────────────────────────────────────────
# The corepack package's shims carry a shebang for the Node that nixpkgs built
# corepack with, not the pinned nodejs. pnpm on that Node fails the engines check
# and compiles native addons for the wrong ABI, so the nodejs services die with
# ERR_DLOPEN_FAILED. These shims run the same corepack scripts on the pinned Node.
#
# corepack also picks the pnpm version from the package.json above the working
# directory, not above `--dir`, so `pnpm --dir products/mobile install` ran the
# root's pnpm against a workspace that pins another. The shims cd there first.
_NODE_SHIM_DIR="$FLOX_ENV_CACHE/node-shims"
# The macOS dev sandbox denies writes to the shim dir, so an activation nested
# inside it keeps the existing shims instead of aborting under `set -e`.
mkdir -p "$_NODE_SHIM_DIR" 2>/dev/null || true
# Resolved now, because $FLOX_ENV sits under the sandbox-writable .flox/run.
_shim_node="$(readlink -f "$FLOX_ENV/bin/node" 2>/dev/null || true)"
for _shim_tool in corepack pnpm pnpx yarn; do
  _shim_target="$(readlink -f "$FLOX_ENV/bin/$_shim_tool" 2>/dev/null || true)"
  [[ -f "$_shim_target" && -x "$_shim_node" ]] || continue
  _shim_tmp="$(mktemp "$_NODE_SHIM_DIR/.$_shim_tool.XXXXXX" 2>/dev/null)" || continue
  cat >"$_shim_tmp" <<EOF
#!/bin/sh
# Generated by .flox/env/on-activate.sh on each activation.
case "\${1:-}" in
  --dir | -C) [ \$# -ge 2 ] && { cd "\$2" || exit 1; shift 2; } ;;
  --dir=*) cd "\${1#--dir=}" || exit 1; shift ;;
esac
exec "$_shim_node" "$_shim_target" "\$@"
EOF
  chmod +x "$_shim_tmp"
  mv -f "$_shim_tmp" "$_NODE_SHIM_DIR/$_shim_tool"
done
unset _shim_tool _shim_target _shim_tmp _shim_node
if [[ ":$PATH:" != *":$_NODE_SHIM_DIR:"* ]]; then
  export PATH="$_NODE_SHIM_DIR:$PATH"
fi
# ── Direnv first-time setup (interactive only) ─────────────────────
if [[ "$_interactive" == true ]] && ! command -v direnv >/dev/null 2>&1 && [[ ! -f "$FLOX_ENV_CACHE/.hush-direnv" ]]; then
  read -p "$(echo -e "${C_BOLD}direnv${C_RESET} recommended for auto-activation. Set up now? (Y/n) ")" -n 1 -r
  echo
  if [[ $REPLY =~ ^[Yy]$ || -z $REPLY ]]; then
    "$FLOX_ENV_CACHE/../env/direnv-setup.sh"
  else
    echo -e "${C_DIM}Skipped. Run '.flox/env/direnv-setup.sh' later if you change your mind.${C_RESET}"
  fi
  touch "$FLOX_ENV_CACHE/.hush-direnv"
  echo
fi

# ── Xcode license check (macOS only) ─────────────────────────────────
# Only check when full Xcode.app is installed (not just Command Line Tools),
# since xcodebuild -license check returns non-zero for CLT-only setups too.
if [[ "$(uname -s)" == "Darwin" ]] && command -v xcodebuild >/dev/null 2>&1 \
   && [[ "$(xcode-select -p 2>/dev/null)" == /Applications/Xcode*.app/* ]]; then
  if ! xcodebuild -license check >/dev/null 2>&1; then
    if [[ "$_interactive" == true ]] && [[ ! -f "$FLOX_ENV_CACHE/.hush-xcode-license" ]]; then
      warn_step "Xcode license not accepted. Native builds may fail."
      read -p "$(echo -e "   Accept Xcode license now? (Y/n) ")" -n 1 -r
      echo
      if [[ $REPLY =~ ^[Yy]$ || -z $REPLY ]]; then
        echo -e "   ${C_DIM}Running: sudo xcodebuild -license accept${C_RESET}"
        if sudo xcodebuild -license accept; then
          done_step "Xcode license accepted"
        else
          echo -e "   ${C_RED}✗${C_RESET} Failed to accept Xcode license"
          echo -e "   ${C_DIM}Run 'sudo xcodebuild -license' manually to resolve.${C_RESET}"
        fi
      else
        touch "$FLOX_ENV_CACHE/.hush-xcode-license"
        echo -e "   ${C_DIM}Skipped. Run 'sudo xcodebuild -license' if builds fail.${C_RESET}"
      fi
      echo
    elif [[ ! -t 0 ]]; then
      echo -e "  ${C_YELLOW}⚠${C_RESET} Xcode license not accepted  ${C_DIM}(run 'sudo xcodebuild -license')${C_RESET}"
    fi
  fi
fi

# ── Header ──────────────────────────────────────────────────────────
_branch=$(git -C "$FLOX_ENV_PROJECT" branch --show-current 2>/dev/null || echo "???")
echo -e "\n${C_CYAN}PostHog dev${C_RESET} ${C_DIM}── ${_branch}${C_RESET}\n"

_activation_start=$(date +%s)

# ── Steps 1, 1b, 2 (kicked off in parallel; uv and pnpm have an AMI cache-skip) ───
# uv sync, pnpm install, and `make phrocs build` are independent -- none
# of them reads or writes the other's outputs. Kick the other two
# off in the background BEFORE foregrounding uv sync, so the wall
# clock is bounded by the slowest single step instead of the sum. uv sync
# stays foregrounded because the completion + man-page steps that follow
# depend on the venv it populates. wait_bg_step shows a spinner for each
# background step that is still running when activation reaches it.
#
# uv sync and pnpm install also check an AMI-bake stamp file (sha256 of the
# lockfile recorded at bake time): when the on-disk hash matches the baked
# hash, the workspace is in the same state as the bake and the subprocess
# would be a no-op, so we skip it entirely. On laptops or pre-stamp
# workspaces the stamps are missing and the checks fall back to running
# normally -- no regression.
#
# The phrocs build gets no stamp. Its Makefile already compares source and
# binary timestamps, so `make` is a no-op when nothing changed. A stamp on
# the built binary would never expire: a devbox pulls master at boot while
# the binary stays the baked one, so the hash matches forever and the box
# keeps running a phrocs that predates the config hogli generates.
_PNPM_LOCK="$FLOX_ENV_PROJECT/pnpm-lock.yaml"
_UV_LOCK="$FLOX_ENV_PROJECT/uv.lock"

# Install receipts for the worktrees that borrow this checkout's node_modules and venv
# (bin/helpers/worktree-borrow.sh compares its lockfile with them). Each receipt reads
# "pending" while an install runs. The lockfile is copied aside when the install starts
# and becomes the receipt only when the install succeeds, so a lockfile that changes
# during the install is never vouched for. A failed install leaves "pending".
_PNPM_RECEIPT="$FLOX_ENV_CACHE/installed-pnpm-lock.yaml"
_UV_RECEIPT="$FLOX_ENV_CACHE/installed-uv.lock"
_mark_install_pending() {
  cp "$1" "$2.next" 2>/dev/null || true
  printf 'pending\n' > "$2" 2>/dev/null || true
}
_record_install() { mv -f "$1.next" "$1" 2>/dev/null || true; }
_install_pending() { [[ "$(cat "$1" 2>/dev/null)" == "pending" ]]; }

_PNPM_BAKED=$(_read_ami_stamp /etc/posthog-coder-ami-pnpm-stamp)
_UV_BAKED=$(_read_ami_stamp /etc/posthog-coder-ami-uv-stamp)

_PNPM_CURRENT=$(_sha256_file "$_PNPM_LOCK")
_UV_CURRENT=$(_sha256_file "$_UV_LOCK")

# A stamp says the lockfile matches the bake, not that this checkout has the
# outputs. A fresh worktree matches every stamp and has neither, so require the
# local tree too or activation skips the install and leaves the worktree empty.
# These probe for what a real install leaves behind rather than a bare directory,
# since both tools create the parent early and populate it afterwards.
_PNPM_SKIP=0
[[ -n "$_PNPM_BAKED" && -n "$_PNPM_CURRENT" && "$_PNPM_BAKED" == "$_PNPM_CURRENT" && -d "$FLOX_ENV_PROJECT/node_modules/.pnpm" ]] && _PNPM_SKIP=1

# Native addons that an older pnpm launcher built for another Node stay that way:
# `pnpm install` reports the tree as up to date and restores them from its cache.
# A native addon exports node_register_module_v<ABI>, so reading the re2 binary tells which
# Node it was built for without running dependency code outside bin/dev-sandbox.
_PNPM_COMMAND="pnpm install"
_RE2_BINARY="$FLOX_ENV_PROJECT/nodejs/node_modules/re2/build/Release/re2.node"
_NODE_ABI="$(node -p process.versions.modules 2>/dev/null || true)"
if [[ -f "$_RE2_BINARY" && -n "$_NODE_ABI" ]] &&
  ! grep -aqE "node_register_module_v${_NODE_ABI}([^0-9]|\$)" "$_RE2_BINARY"; then
  _PNPM_COMMAND="pnpm install && pnpm -r rebuild re2 node-rdkafka lz4 cpu-features"
  _PNPM_SKIP=0
fi
_UV_SKIP=0
[[ -n "$_UV_BAKED" && -n "$_UV_CURRENT" && "$_UV_BAKED" == "$_UV_CURRENT" && -x "$UV_PROJECT_ENVIRONMENT/bin/python" ]] && _UV_SKIP=1
# A failed install can leave the outputs these shortcuts probe for, so retry it instead.
_install_pending "$_PNPM_RECEIPT" && _PNPM_SKIP=0
_install_pending "$_UV_RECEIPT" && _UV_SKIP=0

# Seed repo-local git settings here, because package.json's postinstall runs inside
# the sandbox below, which write-denies .git/config. The postinstall still tries
# blame.ignoreRevsFile for clones that never activate flox (.claude/hooks/setup-cloud.sh
# and friends); under the sandbox that attempt no-ops and this one is what lands.
# Idempotent — the --get short-circuits once the value is set.
git -C "$FLOX_ENV_PROJECT" config --get blame.ignoreRevsFile >/dev/null 2>&1 ||
  git -C "$FLOX_ENV_PROJECT" config blame.ignoreRevsFile .git-blame-ignore-revs >/dev/null 2>&1 ||
  true
# Same for husky's core.hooksPath, which `prepare` sets during the sandboxed pnpm
# install below. husky checks only whether git spawned, not how it exited, so the
# denied write leaves a fresh clone with no hooks and an install that claims success.
# --local, not --get: a global core.hooksPath would satisfy a merged --get and skip
# the seed, leaving the repo pointed at the developer's global hooks dir instead.
git -C "$FLOX_ENV_PROJECT" config --local --get core.hooksPath >/dev/null 2>&1 ||
  git -C "$FLOX_ENV_PROJECT" config core.hooksPath .husky >/dev/null 2>&1 ||
  true

# Sandbox the automatic installs below by default on macOS (opt out with
# POSTHOG_DEV_SANDBOX=0). .env.local isn't loaded at flox-activate time, so check
# it directly — but only when the live env is unset, so shell env keeps precedence.
# The build scripts that run during install (uv sdist hooks, allowlisted pnpm
# builds, cargo build.rs) then execute inside the sandbox, like the runtime path.
# See bin/dev-sandbox.
_DEV_SANDBOX_INSTALLS=0
if [[ "$(uname -s)" == "Darwin" && -x "$FLOX_ENV_PROJECT/bin/dev-sandbox" ]]; then
  _DEV_SANDBOX_INSTALLS=1
  if [[ "${POSTHOG_DEV_SANDBOX:-}" == "0" ]]; then
    _DEV_SANDBOX_INSTALLS=0
  elif [[ -z "${POSTHOG_DEV_SANDBOX:-}" ]] && grep -qE "^[[:space:]]*POSTHOG_DEV_SANDBOX=0[[:space:]]*$" "$FLOX_ENV_PROJECT/.env.local" 2>/dev/null; then
    _DEV_SANDBOX_INSTALLS=0
  fi
fi

# The cached shortcuts below install nothing, so they leave the receipts as they are: a
# receipt only ever records an install that ran here and succeeded.
if [[ "$_PNPM_SKIP" -eq 0 ]]; then
  _mark_install_pending "$_PNPM_LOCK" "$_PNPM_RECEIPT"
  # Recorded inside the job, so a later failing step such as uv sync does not leave a
  # finished Node install marked pending.
  _PNPM_COMMAND="$_PNPM_COMMAND && mv -f $(printf '%q' "$_PNPM_RECEIPT.next") $(printf '%q' "$_PNPM_RECEIPT")"
  _BG_PNPM_LOG=$(mktemp)
  _ACTIVATION_TMPFILES+=("$_BG_PNPM_LOG")
  if [[ "$_DEV_SANDBOX_INSTALLS" -eq 1 ]]; then
    ( "$FLOX_ENV_PROJECT/bin/dev-sandbox" "$_PNPM_COMMAND" ) >"$_BG_PNPM_LOG" 2>&1 &
  elif [[ "$(uname -s)" == "Linux" ]]; then
    # LDFLAGS links against flox's libs, which need the nix glibc. On a host with an
    # older glibc, the host linker then rejects librdkafka's example programs, which
    # node-rdkafka builds but never uses. Scoped to this install so other builds keep strict linking.
    ( LDFLAGS="${LDFLAGS:-} -Wl,--allow-shlib-undefined" bash -c "$_PNPM_COMMAND" ) >"$_BG_PNPM_LOG" 2>&1 &
  else
    ( bash -c "$_PNPM_COMMAND" ) >"$_BG_PNPM_LOG" 2>&1 &
  fi
  _BG_PNPM_PID=$!
  _BG_PNPM_START=$(date +%s)
fi

_BG_PHROCS_LOG=$(mktemp)
_ACTIVATION_TMPFILES+=("$_BG_PHROCS_LOG")
( make -C "$FLOX_ENV_PROJECT/tools/phrocs" build ) >"$_BG_PHROCS_LOG" 2>&1 &
_BG_PHROCS_PID=$!
_BG_PHROCS_START=$(date +%s)

# ── Step 1: Python packages (must run before hogli — it needs Click) ─
if [[ "$_UV_SKIP" -eq 1 ]]; then
  done_step "Python packages (cached)"
else
  _mark_install_pending "$_UV_LOCK" "$_UV_RECEIPT"
  if [[ "$_DEV_SANDBOX_INSTALLS" -eq 1 ]]; then
    run_step "Python packages" "$FLOX_ENV_PROJECT/bin/dev-sandbox" "uv sync"
  else
    run_step "Python packages" uv sync
  fi
  _record_install "$_UV_RECEIPT"
fi

# Expose hogli on PATH via the uv-managed venv
if [[ -d "$UV_PROJECT_ENVIRONMENT/bin" ]]; then
  ln -sf "$FLOX_ENV_PROJECT/bin/hogli" "$UV_PROJECT_ENVIRONMENT/bin/hogli"
fi

# ── Background housekeeping (hogli watch) ───────────────────────────
# Runs the daily stale worktree cleanup, caps the caches on a devbox, and stops an unused local ClickHouse.
# One watcher runs per machine, so skip the spawn when the pid in its lock file is alive.
# POSTHOG_WATCH=0 opts out of all of it; POSTHOG_WORKTREES_AUTOCLEAN=0, POSTHOG_DEVBOX_CACHE_CAPS=0 and
# POSTHOG_CLICKHOUSE_IDLE_STOP_MINUTES=0 turn off one job each.
_WATCH_PID="$(cat "$HOME/.config/posthog/watch.lock" 2>/dev/null || true)"
_WATCH_ALIVE=0
if [[ -n "$_WATCH_PID" ]] && kill -0 "$_WATCH_PID" 2>/dev/null; then
  _WATCH_ALIVE=1
fi
if [[ "${POSTHOG_WATCH:-1}" != "0" ]] && [[ -z "${CI:-}" ]] && [[ -x "$UV_PROJECT_ENVIRONMENT/bin/python" ]] \
  && [[ "$_WATCH_ALIVE" == "0" ]]; then
  mkdir -p "$HOME/.cache/posthog"
  "$UV_PROJECT_ENVIRONMENT/bin/python" -P -m hogli watch >>"$HOME/.cache/posthog/watch.log" 2>&1 &
  disown
fi
unset _WATCH_PID _WATCH_ALIVE

# Install shell completions for hogli
HOGLI_COMPLETION_DIR="$FLOX_ENV_CACHE/completions"
mkdir -p "$HOGLI_COMPLETION_DIR"
# The completions list only the commands in hogli.yaml, so they change only when that file,
# the manifest loader, or their generator changes.
if [[ -d "$UV_PROJECT_ENVIRONMENT/bin" ]] && {
  [[ ! -s "$HOGLI_COMPLETION_DIR/hogli.bash" || ! -s "$HOGLI_COMPLETION_DIR/_hogli" ]] ||
    [[ "$FLOX_ENV_PROJECT/hogli.yaml" -nt "$HOGLI_COMPLETION_DIR/_hogli" ]] ||
    [[ "$FLOX_ENV_PROJECT/tools/hogli/src/hogli/manifest.py" -nt "$HOGLI_COMPLETION_DIR/_hogli" ]] ||
    [[ "$FLOX_ENV_PROJECT/tools/hogli/src/hogli/completion.py" -nt "$HOGLI_COMPLETION_DIR/_hogli" ]]
}; then
  "$UV_PROJECT_ENVIRONMENT/bin/python" \
    -m hogli.completion --shell bash > "$HOGLI_COMPLETION_DIR/hogli.bash" 2>/dev/null || true
  "$UV_PROJECT_ENVIRONMENT/bin/python" \
    -m hogli.completion --shell zsh > "$HOGLI_COMPLETION_DIR/_hogli" 2>/dev/null || true
fi

# Generate hogli man page into the active environment so `man hogli` works. The page also
# documents commands defined in Python, so it is regenerated in the background each time
# instead of making activation wait for it.
HOGLI_MANPAGE_DIR="$UV_PROJECT_ENVIRONMENT/share/man/man1"
if [[ -d "$UV_PROJECT_ENVIRONMENT/bin" ]]; then
  (
    mkdir -p "$HOGLI_MANPAGE_DIR"
    "$UV_PROJECT_ENVIRONMENT/bin/python" \
      "$FLOX_ENV_PROJECT/tools/hogli/scripts/generate_man_page.py" \
      --output "$HOGLI_MANPAGE_DIR/hogli.1"
  ) >/dev/null 2>&1 &
  disown
fi

# ── Step 1b: Build phrocs from source ─────────────────────────────
wait_bg_step "Build phrocs" "$_BG_PHROCS_PID" "$_BG_PHROCS_START" "$_BG_PHROCS_LOG"
if [[ -f "$FLOX_ENV_PROJECT/tools/phrocs/dist/phrocs" && -d "$UV_PROJECT_ENVIRONMENT/bin" ]]; then
  ln -sf "$FLOX_ENV_PROJECT/tools/phrocs/dist/phrocs" "$UV_PROJECT_ENVIRONMENT/bin/phrocs"
fi

# ── Step 2: Node packages ──────────────────────────────────────────
if [[ "$_PNPM_SKIP" -eq 1 ]]; then
  done_step "Node packages (cached)"
else
  wait_bg_step "Node packages" "$_BG_PNPM_PID" "$_BG_PNPM_START" "$_BG_PNPM_LOG"
fi

# ── Step 3: /etc/hosts ──────────────────────────────────────────────
POSTHOG_HOSTS="127.0.0.1 db redis7 kafka clickhouse clickhouse-coordinator objectstorage seaweedfs temporal # posthog"
if grep -qF "$POSTHOG_HOSTS" /etc/hosts; then
  done_step "System hosts"
else
  echo ""
  echo -e "  ${C_YELLOW}┃${C_RESET} ${C_YELLOW}${C_BOLD}Action required${C_RESET}"
  echo -e "  ${C_YELLOW}┃${C_RESET}"
  echo -e "  ${C_YELLOW}┃${C_RESET} PostHog services need hostnames in /etc/hosts."
  echo -e "  ${C_YELLOW}┃${C_RESET} Copy and run this to update them:"
  echo -e "  ${C_YELLOW}┃${C_RESET}"
  echo -e "  ${C_YELLOW}┃${C_RESET}   ${C_DIM}sudo sed -i.bak '/clickhouse-coordinator objectstorage/d' /etc/hosts; echo '${POSTHOG_HOSTS}' | sudo tee -a /etc/hosts${C_RESET}"
  echo -e "  ${C_YELLOW}┃${C_RESET}"
  echo ""
  if [[ "$_interactive" == true ]]; then
    read -n 1 -s -r -p "  Press any key to continue..."
    echo ""
  fi
fi

# ── Step 4: Environment variables ───────────────────────────────────
if [[ ! -f "$DOTENV_FILE" ]] && [[ -f ".env.example" ]]; then
  cp .env.example "$DOTENV_FILE"
fi
if [[ -f "$DOTENV_FILE" ]]; then
  if [[ "${POSTHOG_SKIP_DOTENV:-}" == "1" ]]; then
    done_step "Environment vars (deferred)"
  else
    set -o allexport
    # shellcheck disable=SC1090
    source "$DOTENV_FILE"
    set +o allexport
    done_step "Environment vars"
  fi
else
  warn_step "Environment vars  ${C_DIM}(.env not found)${C_RESET}"
fi

# ── Step 5: Rust toolchain check ───────────────────────────────────
_flox_rustc_ver=$(rustc --version 2>/dev/null | awk '{print $2}')
_rustup_rustc="$HOME/.cargo/bin/rustc"
if [[ -x "$_rustup_rustc" ]] && [[ -n "$_flox_rustc_ver" ]]; then
  _rustup_rustc_ver=$("$_rustup_rustc" --version 2>/dev/null | awk '{print $2}')
  if [[ -n "$_rustup_rustc_ver" ]] && [[ "$_flox_rustc_ver" != "$_rustup_rustc_ver" ]]; then
    warn_step "Rust toolchain mismatch: flox has rustc ${_flox_rustc_ver}, rustup has ${_rustup_rustc_ver}"
    echo -e "    ${C_DIM}Building outside flox will use a different compiler and invalidate the entire cargo cache.${C_RESET}"
    echo -e "    ${C_DIM}Fix: ${C_BOLD}rustup toolchain remove stable${C_RESET}${C_DIM} or always build inside flox.${C_RESET}"
  else
    done_step "Rust toolchain (rustc ${_flox_rustc_ver})"
  fi
elif [[ -n "$_flox_rustc_ver" ]]; then
  done_step "Rust toolchain (rustc ${_flox_rustc_ver})"
fi

# ── Disk space check ───────────────────────────────────────────────
# A full disk breaks installs, builds and Docker in confusing ways, so say so before it gets there.
_disk_used_pct=$(df -P "$HOME" 2>/dev/null | awk 'NR == 2 { sub("%", "", $5); print $5 }')
if [[ "$_disk_used_pct" =~ ^[0-9]+$ ]] && (( _disk_used_pct >= 90 )); then
  _disk_free=$(df -Ph "$HOME" 2>/dev/null | awk 'NR == 2 { print $4 }')
  warn_step "Disk ${_disk_used_pct}% full (${_disk_free} free)"
  echo -e "    ${C_DIM}See what can go: ${C_BOLD}hogli doctor:disk --dry-run${C_RESET}${C_DIM} and ${C_BOLD}hogli worktrees:clean --before 7d --mode deps,build --dry-run${C_RESET}"
fi

# ── Devbox cache sizes ─────────────────────────────────────────────
# A devbox refills a dropped cache quickly from the cloud, and its disk is fixed at creation.
# The other devbox caps run in `hogli watch`. sccache caps itself, so it only needs a smaller size.
if [[ -n "${CODER:-}" ]] && [[ -z "${SCCACHE_CACHE_SIZE:-}" ]]; then
  export SCCACHE_CACHE_SIZE="2G"
fi

# ── macOS SDK check for lld (aarch64-darwin only) ──────────────────
# rust/.cargo/config.toml links Rust via lld here. Newer macOS SDKs add an
# arm64e.x1 slice to their libSystem/libc/libm .tbd stubs. lld cannot parse
# that slice, so it discards the whole stub and every Rust link fails with
# undefined libc symbols. An SDK can lack an arm64-macos slice and still link,
# because lld links arm64 output against an arm64e-macos slice.
# Pin SDKROOT to the newest SDK lld can still read.
if [[ "$(uname -s)-$(uname -m)" == "Darwin-arm64" && -z "${SDKROOT:-}" ]] && command -v lld >/dev/null 2>&1; then
  _sdk_lld_can_link() {
    local tbd="$1/usr/lib/libSystem.tbd" targets
    [[ -r "$tbd" ]] || return 1
    targets=$(awk '/^targets:/{f=1} f{print} f&&/]/{exit}' "$tbd")
    grep -qE '(^|[][[:space:],])arm64e?-macos([][:space:],]|$)' <<<"$targets" &&
      ! grep -qF 'arm64e.x1' <<<"$targets"
  }

  _active_sdk=$(xcrun --show-sdk-path 2>/dev/null)
  if [[ -n "$_active_sdk" ]] && ! _sdk_lld_can_link "$_active_sdk"; then
    _sdk_dirs=(/Library/Developer/CommandLineTools/SDKs)
    _xcode_dev_dir=$(xcode-select -p 2>/dev/null)
    [[ -n "$_xcode_dev_dir" ]] && _sdk_dirs+=("$_xcode_dev_dir/Platforms/MacOSX.platform/Developer/SDKs")

    _lld_sdk=""
    while IFS=$'\t' read -r _ _candidate; do
      if _sdk_lld_can_link "$_candidate"; then
        _lld_sdk="$_candidate"
        break
      fi
    done < <(
      for _dir in "${_sdk_dirs[@]}"; do
        [[ -d "$_dir" ]] || continue
        for _sdk in "$_dir"/MacOSX*.sdk; do
          [[ -d "$_sdk" && ! -L "$_sdk" ]] || continue
          printf '%s\t%s\n' "$(basename "$_sdk")" "$_sdk"
        done
      done | sort -Vr -k1,1
    )

    if [[ -n "$_lld_sdk" ]]; then
      export SDKROOT="$_lld_sdk"
      done_step "macOS SDK ${C_DIM}($(basename "$_lld_sdk"), the newest one lld can link against)${C_RESET}"
    else
      warn_step "No macOS SDK found that lld can link against. Rust builds will fail."
      echo -e "    ${C_DIM}$(basename "$_active_sdk") has an arm64e.x1 slice that lld cannot parse, or no arm64 slice.${C_RESET}"
      echo -e "    ${C_DIM}Fix: install an older SDK, or drop -fuse-ld=lld from rust/.cargo/config.toml.${C_RESET}"
    fi
  fi
  unset -f _sdk_lld_can_link
fi

# ── Summary ─────────────────────────────────────────────────────────
_activation_end=$(date +%s)
_activation_time=$(( _activation_end - _activation_start ))
echo -e "\n${C_DIM}Ready in ${_activation_time}s${C_RESET}"

# ── Interactive welcome ─────────────────────────────────────────────
if [[ "$_interactive" == true ]]; then
  quotes=(
    "At PostHog, we don't follow trends, we set them, like records."
    "Be bold, be fearless, and let's lead the way in tech innovation with beast mode."
    "The future belongs to the bold and the strong."
    "Break the mold, push the limits, and let's redefine what's possible with beast mode on."
    "Our best feature? Still in the pipeline."
    "Mindset matters. Stay positive, stay resilient, and keep grinding."
    "Challenges are just opportunities in disguise."
    "Ownership isn't a task, it's a mindset."
  )

  echo -e "\n${C_DIM}─────────────────────────────────────────────────────────${C_RESET}"
  echo -e "${C_ITALIC}${C_DIM}\"${quotes[$RANDOM % ${#quotes[@]}]}\"${C_RESET}"
  echo -e "${C_DIM}  — James Hawkins (probably)${C_RESET}"
  echo -e "${C_DIM}─────────────────────────────────────────────────────────${C_RESET}"

  echo -e "
${C_ITALIC}You're all set! Here's what you can do:${C_RESET}

${C_GREEN}Start the development environment:${C_RESET}
${C_GREEN}${C_BOLD}hogli start${C_RESET}

${C_DIM}Interactive wizard to configure which services to run:${C_RESET}
${C_GREEN}hogli dev:setup${C_RESET}

${C_ITALIC}Useful processes available in hogli start (phrocs)${C_RESET}
${C_DIM}  press ${C_BOLD}r${C_RESET}${C_DIM} to start manually:${C_RESET}
${C_DIM}  generate-demo-data${C_RESET}          Create a user with demo data
${C_DIM}  storybook${C_RESET}                   Run storybook locally
${C_DIM}  hedgebox-dummy${C_RESET}              Demo environment using your local stack

${C_DIM}─────────────────────────────────────────────────────────${C_RESET}

${C_ITALIC}Tips:${C_RESET}
${C_DIM}  hogli --help${C_RESET}                Browse all available commands
${C_DIM}  hogli migrations:run${C_RESET}        Run pending migrations
${C_DIM}  hogli dev:reset${C_RESET}             Wipe volumes, migrate, load demo data
${C_DIM}  hogli doctor:disk${C_RESET}           Free up disk space from dev bloat
${C_DIM}  ${C_BOLD}q${C_RESET}${C_DIM} / ${C_BOLD}r${C_RESET}${C_DIM} in phrocs${C_RESET}             Quit / restart a process
"
fi

# ── Silent background cleanup ──────────────────────────────────────
# Trim flox logs: drop >7-day-old files and cap total size (see doctor:disk).
# Fire-and-forget after activation. The find fallback (no venv) is age-only.
(
  if [[ -x "$UV_PROJECT_ENVIRONMENT/bin/python" && -f "$FLOX_ENV_PROJECT/bin/hogli" ]]; then
    POSTHOG_TELEMETRY_OPT_OUT=1 "$UV_PROJECT_ENVIRONMENT/bin/python" \
      -m hogli doctor:disk --area=flox-logs --yes >/dev/null 2>&1
  else
    find "$FLOX_ENV_PROJECT/.flox/log" -name "*.log" -type f -mtime +7 -delete 2>/dev/null
  fi
) &
disown
