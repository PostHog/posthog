// The install snippets in the docs and in the app both show this date. The app's own posthog-js
// init in frontend/src/loadPostHogJS.tsx uses 'latest', which customers must not copy, so do not
// reuse that value here. Bump this date after posthog-js releases new config defaults.
export const SDK_DEFAULTS_DATE = '2026-08-30'
