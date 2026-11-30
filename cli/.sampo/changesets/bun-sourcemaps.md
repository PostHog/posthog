---
cargo/posthog-cli: minor
---

`sourcemap upload` and `sourcemap process` upload the sourcemap that `bun build --compile` writes next to an executable, or any other sourcemap with a `debugId` that no bundle references, and `sourcemap inject` keeps a hashbang and Bun's `// @bun` pragma at the top of a bundle, so Bun still runs the bundle and applies its sourcemap.
