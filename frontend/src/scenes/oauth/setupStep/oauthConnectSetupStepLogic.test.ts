import { MOCK_DEFAULT_USER } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import { userLogic } from 'scenes/userLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { Region } from '~/types'

import { oauthAuthorizeLogic } from '../oauthAuthorizeLogic'
import { hogSetupPrompt, oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

describe('oauthConnectSetupStepLogic', () => {
    let logic: ReturnType<typeof oauthConnectSetupStepLogic.build>

    beforeEach(() => {
        useMocks({
            get: { '/api/users/@me/': MOCK_DEFAULT_USER },
            post: { '/oauth/authorize/': () => [200, {}] },
        })
        initKeaTests()
        userLogic.mount()
        logic = oauthConnectSetupStepLogic()
        logic.mount()
    })

    afterEach(() => {
        logic.unmount()
    })

    it.each([
        { name: 'skipping from the list of options', leave: () => logic.actions.skip(), exit: 'skip' },
        {
            name: 'continuing from the pull request option',
            leave: () => {
                logic.actions.selectOption('github')
                logic.actions.continueToClient()
            },
            exit: 'github',
        },
    ])('records $exit as the exit after $name', async ({ leave, exit }) => {
        await expectLogic(logic, leave).toFinishAllListeners()

        expect(oauthAuthorizeLogic.values.setupStepExit).toBe(exit)
    })

    it.each([
        { region: Region.US, cloud: 'My PostHog account is on US Cloud.' },
        { region: Region.EU, cloud: 'My PostHog account is on EU Cloud.' },
    ])('tells the coding agent which cloud a $region account is on', ({ region, cloud }) => {
        const prompt = hogSetupPrompt(region)

        expect(prompt).toContain(cloud)
        expect(prompt).toContain('run `hog setup`,')
        expect(prompt).not.toContain('--region')
    })
})
