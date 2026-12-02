---
npm/hog: minor
---

Add `hog error-tracking bundle`, which bundles the Java and Kotlin source files of a build so error tracking shows source code on JVM stack frames. `upload` sends the bundle, and `process` bundles and uploads folders of the new `jvm` kind in one step. With `--meta-out`, `upload` and `process` write the bundle ID and the release ID into `posthog-meta.properties` for the PostHog server SDK.
