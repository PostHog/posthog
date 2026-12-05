---
npm/hog: patch
---

`hog error-tracking upload` and `process` now take `--source-root <folder>` with `--include-source`, as posthog-cli does, to bundle only the source files inside that folder. hog's port of `--include-source` had left the option out. For Flutter `.symbols` files, pass your app's `lib` folder so the Flutter SDK's sources stay out.
