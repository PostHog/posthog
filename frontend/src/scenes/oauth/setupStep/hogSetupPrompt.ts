import { type PreflightStatus, Region } from '~/types'

const SETUP_PROMPT = 'Set up PostHog with https://posthog.com/install.sh'

// hog logs an agent in to US Cloud unless the user asked for the EU, and an EU account would sign up again there.
export function hogSetupPrompt(region: PreflightStatus['region'] | undefined): string {
    return region === Region.EU ? `${SETUP_PROMPT}. My PostHog account is on the EU cloud.` : SETUP_PROMPT
}
