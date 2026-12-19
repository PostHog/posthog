import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { teamLogic } from 'scenes/teamLogic'

import { initKeaTests } from '~/test/init'
import type { TeamType } from '~/types'

import { aiHandoffsLandingLogic, shouldOpenAiHandoffsFirst } from './aiHandoffsLandingLogic'

describe('aiHandoffsLandingLogic', () => {
    beforeEach(() => {
        initKeaTests()
    })

    test.each([
        [
            'arriving from another product',
            { available: true, previousPathname: '/insights', hasSearchParams: false },
            true,
        ],
        [
            'switching from the handoffs tab',
            { available: true, previousPathname: '/support/handoffs', hasSearchParams: false },
            false,
        ],
        [
            'going back from a ticket',
            { available: true, previousPathname: '/support/tickets/12', hasSearchParams: false },
            false,
        ],
        ['a reload or a typed URL', { available: true, previousPathname: null, hasSearchParams: false }, false],
        [
            'a link that carries filters',
            { available: true, previousPathname: '/insights', hasSearchParams: true },
            false,
        ],
        [
            'the tab is not available',
            { available: false, previousPathname: '/insights', hasSearchParams: false },
            false,
        ],
    ])('%s', (_name, input, expected) => {
        expect(shouldOpenAiHandoffsFirst(input)).toBe(expected)
    })

    test.each([
        ['flag on and agent on', true, true, true],
        ['flag off', false, true, false],
        ['agent off', true, false, false],
    ])('available with %s', async (_name, flagOn, agentOn, expected) => {
        featureFlagLogic.mount()
        featureFlagLogic.actions.setFeatureFlags([], { [FEATURE_FLAGS.PRODUCT_SUPPORT_AI_HANDOFFS]: flagOn })
        teamLogic.mount()
        teamLogic.actions.loadCurrentTeamSuccess({
            ...teamLogic.values.currentTeam,
            conversations_enabled: true,
            conversations_settings: { ai_suggestions_enabled: agentOn },
        } as TeamType)
        const logic = aiHandoffsLandingLogic()
        logic.mount()

        await expectLogic(logic).toMatchValues({ available: expected })
    })

    it('remembers the page a person came from', async () => {
        router.actions.push('/insights')
        const logic = aiHandoffsLandingLogic()
        logic.mount()

        router.actions.push('/support/tickets')
        // A filter change replaces the URL without leaving the page, so it is not a new page.
        router.actions.replace('/support/tickets', { status: 'open' })

        await expectLogic(logic).toMatchValues({ previousPathname: '/insights' })
    })
})
