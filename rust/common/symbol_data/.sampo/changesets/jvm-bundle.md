---
cargo/posthog-symbol-data: minor
---

Add the `JvmBundle` type, which holds the source files of a JVM build, keyed by package path, and an optional ProGuard mapping. It compresses each file on its own, and `IndexedJvmBundle` reads one file without decompressing the others. A bundle holds at most `MAX_JVM_BUNDLE_SOURCES` source files, and reading a larger one fails with the new `TooManyEntries` error. A JVM bundle must be in an uncompressed version 2 container, as `write` makes it. Reading or sizing one in any other container fails with the new `UnsupportedContainer` error.
