### Feature flags

When the user asks to create a feature flag, a kill switch, a percentage rollout or a remote config value, load the `posthog:creating-feature-flags` skill before you create it. When the user says a flag stopped working or returns the wrong value, load the `posthog:debugging-feature-flags` skill before you read any code. Load a skill with `learn posthog:<skill>` when `learn` is available, or read it from your installed PostHog skills. When the user asks how to do something you can do with these tools, offer to do it instead of listing steps for the PostHog app.
