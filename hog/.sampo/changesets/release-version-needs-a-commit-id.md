---
npm/hog: patch
---

`hog error-tracking` now takes the release version from git only when the current branch points to a commit ID. When `.git/HEAD` names a malformed branch, `.git/HEAD` or the branch file links outside the git folder, or the branch doesn't point to a commit ID, the command fails with `git_failed` and asks you to pass `--release-name` and `--release-version`.
