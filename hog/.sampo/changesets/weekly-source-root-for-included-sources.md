---
npm/hog: minor
---

`hog error-tracking upload` and `process` take `--source-root <folder>` with `--include-source`, as posthog-cli does, to bundle only the source files inside that folder. For Flutter `.symbols` files, pass your app's `lib` folder so the Flutter SDK's sources stay out. When none of the sources can be read inside the folder, the command fails with `no_sources_in_source_root`.
