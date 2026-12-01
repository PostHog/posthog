#!/usr/bin/env bash
# Prints one JSON line per review thread on merged PRs that touched the given paths.
# Keeps threads that a person opened, and PostHog Review findings with their reactions.
# Usage: collect-review-threads.sh <since YYYY-MM-DD> <path> [<path>...]
# shellcheck disable=SC2016  # the jq filter and the sh -c script expand their own $ variables
set -euo pipefail

if [ $# -lt 2 ]; then
    echo "usage: $0 <since YYYY-MM-DD> <path> [<path>...]" >&2
    exit 2
fi
since=$1
shift

if [ -z "$(git log -1 --before="$since" --format=%h)" ]; then
    echo "error: this clone's history does not reach $since. Run 'git fetch --shallow-since=$since' first." >&2
    exit 1
fi

prefixes=$(printf '%s\n' "${@%/}" | jq -Rnc '[inputs + "/"]')
filter="${prefixes}"' as $p | .[]
  | select(.in_reply_to_id == null)
  | select(.user.type != "Bot" or .user.login == "posthog[bot]")
  | select(any(.path | startswith($p[]); .))
  | {url: .html_url, path, author: .user.login, up: .reactions["+1"], down: .reactions["-1"], body: .body[0:800]}
  | @json'

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

git log --since="$since" --format=%s -- "$@" |
    sed -nE 's/.*\(#([0-9]+)\)$/\1/p' |
    sort -un |
    xargs -P 8 -I{} sh -c 'gh api --paginate "repos/PostHog/posthog/pulls/$1/comments" --jq "$2" > "$3/$1"' _ {} "$filter" "$out"

find "$out" -type f -exec cat {} +
