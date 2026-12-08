---
npm/hog: minor
---

`hog error-tracking bundle` and `process` take `--mapping` for an obfuscated JVM build, and put its ProGuard or R8 mapping into the bundle with the sources, so PostHog deobfuscates each frame before it shows its code. A mapping larger than the 512 MB PostHog reads fails the command.
