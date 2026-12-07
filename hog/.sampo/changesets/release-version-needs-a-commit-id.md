---
npm/hog: patch
---

`hog error-tracking` now takes the release version from git only when the current branch's file in `.git/refs/heads` holds a commit ID. When `.git/HEAD` names a branch outside that folder, or the branch file holds anything other than a commit ID, the command fails with `git_failed` and asks you to pass `--release-name` and `--release-version`.
