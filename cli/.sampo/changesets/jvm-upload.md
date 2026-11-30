---
cargo/posthog-cli: minor
---

Add `jvm upload`, which uploads the Java and Kotlin sources of a build so error tracking shows source code on JVM stack frames. With `--meta-out`, it writes the id of the upload and the id of the build's release into `posthog-meta.properties`, for the PostHog server SDK to send with each exception. The sources are uploaded without a release, so a new release with unchanged sources uploads nothing.
