---
cargo/posthog-cli: patch
---

Commands that create a release now fail when `.git/HEAD` names a branch outside `.git/refs/heads`, or when the branch file holds anything other than a commit ID. `exp schema pull` no longer writes to an `output_path` from `posthog.json` that is outside the current directory. Pass `--output` to write somewhere else.
