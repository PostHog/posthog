import { Region } from '~/types'

const HOG_INSTALL_COMMAND = 'npm install -g hog'
const HOG_INSTALL_SCRIPT = 'curl -fsSL https://releases.posthog.com/hog/install.sh | sh'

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
    ].join('\n')
}
