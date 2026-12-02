import { Region } from '~/types'

import { hogSetupPrompt } from './hogSetupPrompt'

describe('hogSetupPrompt', () => {
    it.each([
        { region: Region.US, cloud: 'My PostHog account is on US Cloud.' },
        { region: Region.EU, cloud: 'My PostHog account is on EU Cloud.' },
    ])('writes a coding agent prompt for a $region account', ({ region, cloud }) => {
        const prompt = hogSetupPrompt(region)

        expect(prompt).toContain(cloud)
        expect(prompt).toContain('run `hog setup`,')
        expect(prompt).not.toContain('--region')
        expect(prompt).toContain("If you can't install hog or a PostHog SDK")
        expect(prompt).toContain('https://posthog.com/docs/libraries/js')
        expect(prompt).toContain('https://posthog.com/docs/api/capture')
    })
})
