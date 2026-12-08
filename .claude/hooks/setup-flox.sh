#!/bin/bash
# SessionStart hook: capture flox environment and write to CLAUDE_ENV_FILE
# so that all subsequent Bash commands have python, node, pytest, etc. on PATH.
#
# CLAUDE_ENV_FILE is only available in SessionStart hooks:
# https://code.claude.com/docs/en/hooks#sessionstart

# Skip on Claude web (no flox there) or if CLAUDE_ENV_FILE isn't set
if [ "$CLAUDE_CODE_REMOTE" = "true" ] || [ -z "$CLAUDE_ENV_FILE" ]; then
  exit 0
fi

# Skip if flox isn't installed
if ! command -v flox &>/dev/null; then
  exit 0
fi

PROJECT_DIR="${CLAUDE_PROJECT_DIR:-$(pwd)}"
VENV_DIR="$PROJECT_DIR/.flox/cache/venv"
CACHE_FILE="$PROJECT_DIR/.flox/cache/claude-env-cache"
FLOX_MANIFEST="$PROJECT_DIR/.flox/env/manifest.toml"

# Checksum the flox manifest to auto-invalidate cache on env changes.
# On macOS md5/md5sum live in /sbin, which isn't on the PATH a SessionStart hook
# inherits. Without them MANIFEST_HASH stays empty, the fast path below is always
# skipped, and every session pays for a full `flox activate`.
PATH="$PATH:/sbin:/usr/sbin"

MANIFEST_HASH=""
if [ -f "$FLOX_MANIFEST" ]; then
  # on-activate.sh exports variables too, so an edit there must also invalidate the cache.
  ENV_SOURCES=("$FLOX_MANIFEST")
  [ -f "$PROJECT_DIR/.flox/env/on-activate.sh" ] && ENV_SOURCES+=("$PROJECT_DIR/.flox/env/on-activate.sh")
  if command -v md5sum &>/dev/null; then
    MANIFEST_HASH=$(cat "${ENV_SOURCES[@]}" | md5sum | awk '{print $1}')
  elif command -v md5 &>/dev/null; then
    MANIFEST_HASH=$(cat "${ENV_SOURCES[@]}" | md5 -q)
  elif command -v shasum &>/dev/null; then
    MANIFEST_HASH=$(cat "${ENV_SOURCES[@]}" | shasum | awk '{print $1}')
  fi
fi

# Claude Code keeps one CLAUDE_ENV_FILE for the whole session and runs SessionStart
# again on every resume and compaction. It prepends the file to every Bash command, so
# a block appended on each start grows the file until every command fails with
# "argument list too long". Each block ends with a marker line that carries the
# checksum of its exports. When the file ends with the marker of the same block, that
# block is the last thing sourced and is in effect, so the hook skips it. In every
# other case the hook appends: a changed environment, a switch back to an earlier
# manifest, a partial block, or lines written after the marker by another version of
# this hook. The hook only appends, because lines in the file that this hook did not
# write are not its to remove.
append_env_block() {
  local block="$1" marker
  marker="# setup-flox block: $(printf '%s' "$block" | cksum | awk '{print $1 "-" $2}')"
  if [ "$(tail -n 1 "$CLAUDE_ENV_FILE" 2>/dev/null)" != "$marker" ]; then
    # The leading newline starts the block on its own line when the file does not
    # end with one.
    printf '\n%s\n%s\n' "$block" "$marker" >> "$CLAUDE_ENV_FILE"
  fi
}

# Fast path: reuse cached env if manifest hash matches
if [ -f "$CACHE_FILE" ] && [ -n "$MANIFEST_HASH" ]; then
  CACHED_HASH=$(head -1 "$CACHE_FILE" | sed 's/^# manifest-hash: //')
  if [ "$CACHED_HASH" = "$MANIFEST_HASH" ]; then
    append_env_block "$(tail -n +2 "$CACHE_FILE")"
    exit 0
  fi
fi

# Slow path: capture the flox activation environment.
#
# `flox activate` can block forever: an activation that was started elsewhere and
# never finished (e.g. one left blocked on a terminal's stdin) pins the shared env
# state at "Starting", and every later activation waits on it. The hook's own
# `timeout` in .claude/settings.json caps that, so a wedged activation costs the
# session a warning instead of a startup that never completes.
FLOX_ENV_SNAPSHOT=$(flox activate --dir "$PROJECT_DIR" -- bash -c 'printenv' 2>/dev/null)

if [ $? -ne 0 ] || [ -z "$FLOX_ENV_SNAPSHOT" ]; then
  echo "Warning: flox activate failed, skipping env setup" >&2
  exit 0
fi

ENV_CONTENT=""
while IFS='=' read -r key value; do
  ENV_CONTENT="${ENV_CONTENT}$(printf 'export %s=%q\n' "$key" "$value")"$'\n'
done < <(echo "$FLOX_ENV_SNAPSHOT" | grep -E "^(PATH|FLOX_|UV_PROJECT_ENVIRONMENT|OPENSSL_|LDFLAGS|CPPFLAGS|RUST_|LIBRARY_PATH|MANPATH|DOTENV_FILE|DEBUG|POSTHOG_SKIP_MIGRATION_CHECKS|FLAGS_REDIS_URL|RUSTC_WRAPPER|SCCACHE_|MYPY_CACHE_DIR)=")

if [ -d "$VENV_DIR/bin" ]; then
  ENV_CONTENT="${ENV_CONTENT}export PATH=\"${VENV_DIR}/bin:\$PATH\""$'\n'
  ENV_CONTENT="${ENV_CONTENT}export VIRTUAL_ENV=\"${VENV_DIR}\""$'\n'
fi

mkdir -p "$(dirname "$CACHE_FILE")"
append_env_block "$(printf '%s' "$ENV_CONTENT")"
printf '# manifest-hash: %s\n%s' "$MANIFEST_HASH" "$ENV_CONTENT" > "$CACHE_FILE"

exit 0
