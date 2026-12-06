export type SetupCloud = 'us' | 'eu'

const INSTALL_PROMPT = 'Set up PostHog with https://posthog.com/install.sh'

export function installPrompt(cloud: SetupCloud | null): string {
    return cloud === 'eu' ? `${INSTALL_PROMPT}. My PostHog account is on the EU cloud.` : INSTALL_PROMPT
}
