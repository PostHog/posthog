---
cargo/posthog-cli: patch
---

Commands that create a release now fail when `.git/HEAD` names a malformed branch, when `.git/HEAD` or the branch file links outside the git folder, or when the branch doesn't point to a commit ID. `exp schema pull` no longer writes outside the current directory unless you choose a path there: it refuses an `output_path` from `posthog.json` that is outside the current directory, a path inside it that leads outside through a link, and a `posthog.json` that links outside it. Pass `--output` to write somewhere else.
