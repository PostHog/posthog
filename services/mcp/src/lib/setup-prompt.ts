export type SetupCloud = 'us' | 'eu'

const INSTALL_REQUEST = 'Set up PostHog with https://posthog.com/install.sh.'
export const ASK_BEFORE_REPLAY = 'Ask me before you turn on session replay.'

export function installPrompt(cloud: SetupCloud | null): string {
    return cloud === 'eu'
        ? `${INSTALL_REQUEST} My PostHog account is on the EU cloud. ${ASK_BEFORE_REPLAY}`
        : `${INSTALL_REQUEST} ${ASK_BEFORE_REPLAY}`
}
