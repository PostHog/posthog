---
npm/hog: minor
---

`hog error-tracking upload` and `process` upload the sourcemap that `bun build --compile --sourcemap=external` writes next to an executable, under its debug ID, and skip the executable.
