---
npm/hog: minor
---

`hog setup` looks in your app for tools whose data PostHog can import into the data warehouse, such as Stripe, Supabase or a Postgres database, and ends with a link to connect each one. It reads package names, `.env` key names and script tags, never `.env` values. With telemetry on, it also records what it found in your project, as the Wizard does.
