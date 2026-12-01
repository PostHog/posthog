#!/usr/bin/env bash
# Prints one JSON line per review thread on merged PRs that touched the given directories.
# Keeps threads that a person opened, and PostHog Review findings with their reactions and first reply.
# Usage: collect-review-threads.sh <since YYYY-MM-DD> <dir> [<dir>...]
# Each <dir> is relative to the repository root, such as products/workflows.
# shellcheck disable=SC2016  # the jq filter and the sh -c script expand their own $ variables
set -euo pipefail

if [ $# -lt 2 ]; then
    echo "usage: $0 <since YYYY-MM-DD> <dir> [<dir>...]" >&2
    exit 2
fi
since=$1
shift
cd "$(git rev-parse --show-toplevel)"

for dir in "$@"; do
    case "$dir" in
        /* | ./* | ../* | .) dir="" ;;
    esac
    if [ -z "$dir" ] || [ ! -d "$dir" ]; then
        echo "error: each path must be a directory relative to the repository root, such as products/workflows" >&2
        exit 2
    fi
done

if [ -z "$(git log -1 --before="$since" --format=%h)" ]; then
    echo "error: this clone's history does not reach $since. Run 'git fetch --unshallow' first." >&2
    exit 1
fi

prefixes=$(printf '%s\n' "${@%/}" | jq -Rnc '[inputs + "/"]')
filter="${prefixes}"' as $p | add as $all | $all[]
  | select(.in_reply_to_id == null)
  | select(.user.type != "Bot" or .user.login == "posthog[bot]")
  | select(any(.path | startswith($p[]); .))
  | . as $c | [$all[] | select(.in_reply_to_id == $c.id)] as $replies
  | {url: .html_url, path, author: .user.login, up: .reactions["+1"], down: .reactions["-1"], body: .body[0:800],
     replies: ($replies | length), first_reply: ($replies[0].body // "" | .[0:400])}
  | @json'

out=$(mktemp -d)
trap 'rm -rf "$out"' EXIT

git log --since="$since" --format=%s -- "$@" |
    sed -nE 's/.*\(#([0-9]+)\)$/\1/p' |
    sort -un |
    xargs -P 8 -I{} sh -c '
        if gh api --paginate --slurp "repos/PostHog/posthog/pulls/$1/comments?per_page=100" > "$3/$1.json" 2> "$3/$1.err"; then
            jq -r "$2" "$3/$1.json" > "$3/$1.jsonl"
        else
            echo "warning: skipped PR $1: $(head -c 200 "$3/$1.err")" >&2
        fi
    ' _ {} "$filter" "$out"

find "$out" -name '*.jsonl' -exec cat {} +
