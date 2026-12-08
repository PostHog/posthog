---
npm/hog: patch
---

When hog can't write its lock file or read or save your login while it renews it, for example in a sandbox that blocks hog's folder, the command now fails with `lock_unwritable`, `login_unreadable` or `login_not_saved` and a hint that names the folder. Before, it failed with `internal_error` and no hint.
