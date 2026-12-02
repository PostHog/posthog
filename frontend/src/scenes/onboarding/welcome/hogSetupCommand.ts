import { Region } from '~/types'

const HOG_INSTALL_COMMAND = 'npm install -g hog'
const HOG_INSTALL_SCRIPT = 'curl -fsSL https://releases.posthog.com/hog/install.sh | sh'
const SNIPPET_DOCS_URL = 'https://posthog.com/docs/libraries/js'
const CAPTURE_API_DOCS_URL = 'https://posthog.com/docs/api/capture'

export const HOG_SETUP_COMMAND = `${HOG_INSTALL_COMMAND} && hog setup`

// hog logs an agent in to US Cloud unless the user asked for the EU, and an EU account would sign up again there.
const ACCOUNT_REGIONS: Partial<Record<Region, string>> = {
    [Region.US]: 'US Cloud',
    [Region.EU]: 'EU Cloud',
}

export function buildHogSetupPrompt(region: Region | null | undefined): string {
    const accountRegion = region ? ACCOUNT_REGIONS[region] : undefined
    const intro = "Set up PostHog in this app with hog, PostHog's command line."
    return [
        accountRegion ? `${intro} My PostHog account is on ${accountRegion}.` : intro,
        '',
        `1. If \`hog --version\` fails, install hog with \`${HOG_INSTALL_COMMAND}\`. If npm can't install it, run \`${HOG_INSTALL_SCRIPT}\` instead.`,
        "2. In the app's folder, run `hog setup`, and keep following the steps it returns until it says setup is done.",
        "3. If you can't install hog or a PostHog SDK, for example because this environment blocks package installs, set up PostHog without installing a package:",
        `   - For a website, add PostHog's JavaScript snippet to its HTML: ${SNIPPET_DOCS_URL}`,
        `   - Otherwise, send events with the capture API: ${CAPTURE_API_DOCS_URL}`,
        "   Both need my project token, which is in my PostHog project settings. Ask me for it if you don't have it.",
    ].join('\n')
}
