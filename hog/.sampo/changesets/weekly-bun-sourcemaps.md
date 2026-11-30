---
npm/hog: minor
---

`hog error-tracking upload` and `process` upload the sourcemap that `bun build --compile` writes next to an executable, or any other sourcemap with a `debugId` that no bundle references, and `inject` keeps a hashbang and Bun's `// @bun` pragma at the top of a bundle, so Bun still runs the bundle and applies its sourcemap.
