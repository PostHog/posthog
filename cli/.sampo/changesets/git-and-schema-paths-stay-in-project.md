---
cargo/posthog-cli: patch
---

Commands that create a release now fail when `.git/HEAD` names a malformed branch, or when the branch doesn't point to a commit ID. `exp schema pull` no longer writes to an `output_path` from `posthog.json` that is outside the current directory. Pass `--output` to write somewhere else.
