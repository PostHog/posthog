import { Region } from '~/types'

import { hogSetupPrompt } from './hogSetupPrompt'

describe('hogSetupPrompt', () => {
    it.each([
        { instance: 'US Cloud', region: Region.US, prompt: 'Set up PostHog with https://posthog.com/install.sh' },
        {
            instance: 'EU Cloud',
            region: Region.EU,
            prompt: 'Set up PostHog with https://posthog.com/install.sh. My PostHog account is on the EU cloud.',
        },
        {
            instance: 'a self-hosted instance',
            region: null,
            prompt: 'Set up PostHog with https://posthog.com/install.sh',
        },
    ])('writes the coding agent prompt for $instance', ({ region, prompt }) => {
        expect(hogSetupPrompt(region)).toBe(prompt)
    })
})
