# Feature flag best practices

These come from the [feature flag best practices](https://posthog.com/docs/feature-flags/best-practices) docs.

- Name the key for what it does, add a suffix for its purpose like `-release` or `-experiment`, and word an on/off flag positively.
- Start a new release at 5 to 10%, check it, then raise it.
- Warn before targeting a "Latest" person property, like the latest current URL. Its value changes with every event, so people move in and out of the flag.
- Persist a flag across login only when the person needs it. It's a stopgap for identity problems, not a default.
