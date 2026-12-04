---
npm/hog: patch
---

`hog error-tracking upload` and `process` now skip a JavaScript bundle without a sourcemap when you pass it as a path or on stdin, and list it as skipped, as they do in a folder. Before, the whole upload stopped with `unknown_artifact`, which broke uploads from the posthog-js bundler plugins.
