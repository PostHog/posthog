# Hedge Goods

A small Next.js store. Run it with `npm run dev`.

<!-- posthog:setup:start -->
## PostHog

This folder sends data to PostHog project 4242 on https://us.posthog.com, set in `posthog.json`. Start PostHog tasks with these commands:

- Adding tracking for a new feature: `hog skills read instrument-product-analytics`
- Feature flags and experiments: `hog skills read instrument-feature-flags`, `hog skills read creating-experiments`
- Debugging errors (error tracking): `hog skills read instrument-error-tracking`
- Logs, metrics, and tracing (APM): `hog skills search logs`, `hog skills read instrument-metrics`, `hog skills search tracing`
- Querying data from other tools (data warehouse): `hog skills search data warehouse source`
- Tracking how agents use an MCP server (MCP analytics): `hog skills search mcp analytics`
- Checking metrics or answering product questions: `hog query run "<HogQL>"` (see `hog skills search query data` for how to write HogQL)
- Sending PostHog's browser requests through the app's own domain (reverse proxy): `hog skills read instrument-reverse-proxy`
- Anything else: `hog skills search <keywords>`
<!-- posthog:setup:end -->
