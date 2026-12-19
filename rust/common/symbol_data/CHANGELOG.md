# posthog-symbol-data

## 0.6.0

### Minor changes

- [0eee56b2861](https://github.com/PostHog/posthog/commit/0eee56b28614be590946e98a13b37c9a28cd1da6) Add the `JvmBundle` type, which holds the source files of a JVM build, keyed by package path, and an optional ProGuard mapping. It compresses each file on its own, and `IndexedJvmBundle` reads one file without decompressing the others. A bundle holds at most `MAX_JVM_BUNDLE_SOURCES` source files, and reading a larger one fails with the new `TooManyEntries` error. A JVM bundle must be in an uncompressed version 2 container, as `write` makes it. Reading or sizing one in any other container fails with the new `UnsupportedContainer` error.

## 0.5.2

### Patch changes

- [3ce4961ba49](https://github.com/PostHog/posthog/commit/3ce4961ba49a13425f8083bbd79b64c54d2479c7) Restore automated crates.io publishing for symbol data releases.

## 0.5.1

### Patch changes

- [0abf755775d](https://github.com/PostHog/posthog/commit/0abf755775d15584d8977221d22390bc95428267) Include decompressed-size metadata in new symbol-data containers so servers can limit memory-heavy parsing accurately.
