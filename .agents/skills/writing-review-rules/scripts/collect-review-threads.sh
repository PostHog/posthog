#!/usr/bin/env bash
# Prints one JSON line per review thread on merged PRs that touched the given paths.
# Keeps threads that a person opened, and PostHog Review findings with their reactions.
# Usage: collect-review-threads.sh <since YYYY-MM-DD> <path> [<path>...]
set -euo pipefail

if [ $# -lt 2 ]; then
    echo "usage: $0 <since YYYY-MM-DD> <path> [<path>...]" >&2
    exit 2
fi
since=$1
shift

prefixes=$(printf '%s\n' "$@" | jq -R . | jq -sc .)
filter="${prefixes} as \$p | .[]
  | select(.in_reply_to_id == null)
  | select(.user.type != \"Bot\" or .user.login == \"posthog[bot]\")
  | select(.path as \$f | any(\$p[]; . as \$x | \$f | startswith(\$x)))
  | {url: .html_url, path, author: .user.login, up: .reactions[\"+1\"], down: .reactions[\"-1\"], body: .body[0:800]}
  | @json"

git log --since="$since" --format=%s -- "$@" |
    sed -nE 's/.*\(#([0-9]+)\)$/\1/p' |
    sort -un |
    xargs -P 8 -I{} gh api --paginate "repos/PostHog/posthog/pulls/{}/comments" --jq "$filter"
