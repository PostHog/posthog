import { type PreflightStatus, Region } from '~/types'

const HOG_INSTALL_COMMAND = 'npm install -g hog'
const HOG_INSTALL_SCRIPT = 'curl -fsSL https://releases.posthog.com/hog/install.sh | sh'
const SNIPPET_DOCS_URL = 'https://posthog.com/docs/libraries/js'
const CAPTURE_API_DOCS_URL = 'https://posthog.com/docs/api/capture'

// hog logs an agent in to US Cloud unless the user asked for the EU, and an EU account would sign up again there.
// The prompt names the cloud in words: `--region` on its own makes `hog setup` ask the agent for more answers.
const ACCOUNT_CLOUDS: Partial<Record<Region, string>> = {
    [Region.US]: 'US Cloud',
    [Region.EU]: 'EU Cloud',
}

export function hogSetupPrompt(region: PreflightStatus['region'] | undefined): string {
    const accountCloud = region ? ACCOUNT_CLOUDS[region] : undefined
    const intro = "Set up PostHog in this app with hog, PostHog's command line."
    return [
        accountCloud ? `${intro} My PostHog account is on ${accountCloud}.` : intro,
        '',
        // Every command `hog setup` returns starts with a bare `hog`, so a one-off `npx hog` run is not enough.
        `1. If \`hog --version\` fails, install hog with \`${HOG_INSTALL_COMMAND}\`. If npm can't install it, run \`${HOG_INSTALL_SCRIPT}\` instead.`,
        "2. In the app's folder, run `hog setup`, and keep following the steps it returns until it says setup is done.",
        "3. If you can't install hog or a PostHog SDK, for example because this environment blocks package installs, set up PostHog without installing a package:",
        `   - For a website, add PostHog's JavaScript snippet to its HTML: ${SNIPPET_DOCS_URL}`,
        `   - Otherwise, send events with the capture API: ${CAPTURE_API_DOCS_URL}`,
        "   Both need my project token, which is in my PostHog project settings. Ask me for it if you don't have it.",
    ].join('\n')
}
