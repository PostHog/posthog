// pinned: the `connect_from` value of the setup step after OAuth consent. The server's connect allowlist in
// posthog/api/integration_connect.py lists it too, and AccountConnected sends the person back to their tab for it.
export const OAUTH_SETUP_STEP_CONNECT_FROM = 'oauth_setup_step'
