import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'

import { messagingOverviewLogic, selectionLimitReason } from './messagingOverviewLogic'

const OVERVIEW = { filter_options: [], messages: [], count: 0, tab_counts: {} }

describe('messagingOverviewLogic', () => {
    let logic: ReturnType<typeof messagingOverviewLogic.build>
    let requests: Record<string, string>[]

    async function open(url: string, flags: string[]): Promise<void> {
        featureFlagLogic.actions.setFeatureFlags(flags, Object.fromEntries(flags.map((flag) => [flag, true])))
        router.actions.push(url)
        logic = messagingOverviewLogic()
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
    }

    beforeEach(() => {
        requests = []
        useMocks({
            get: {
                '/api/projects/:team_id/hog_flows/messaging_overview/': ({ request }) => {
                    requests.push(Object.fromEntries(new URL(request.url).searchParams))
                    return [200, OVERVIEW]
                },
            },
        })
        initKeaTests()
    })

    afterEach(() => logic.unmount())

    it.each([
        ['the defaults', '/messaging', { date_from: '7d', tab: 'all', limit: '25', offset: '0' }],
        [
            'every param in the URL',
            '/messaging?date_from=30d&messages=flow-1,flow-2&tab=live&page=3',
            { date_from: '30d', tab: 'live', limit: '25', offset: '50', workflow_ids: 'flow-1,flow-2' },
        ],
        [
            'unknown values, which fall back to the defaults',
            '/messaging?date_from=1y&tab=archived&page=-2',
            { date_from: '7d', tab: 'all', limit: '25', offset: '0' },
        ],
    ])('requests %s once on open', async (_, url, request) => {
        await open(url, [FEATURE_FLAGS.EMAIL_MESSAGING_HOME])

        expect(requests).toEqual([request])
        expect(logic.values.overview).toEqual(OVERVIEW)
    })

    it('starts a changed filter from the first page, sends one request for a burst of selections, and writes it to the URL', async () => {
        await open('/messaging?page=2', [FEATURE_FLAGS.EMAIL_MESSAGING_HOME])

        logic.actions.setTab('needs_attention')
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setWorkflowIds(['flow-2'])
        logic.actions.setWorkflowIds(['flow-1'])
        await expectLogic(logic).toFinishAllListeners()

        expect(requests).toHaveLength(3)
        expect(requests.at(-1)).toEqual({
            date_from: '7d',
            tab: 'needs_attention',
            limit: '25',
            offset: '0',
            workflow_ids: 'flow-1',
        })
        expect(router.values.searchParams).toEqual({ tab: 'needs_attention', messages: 'flow-1' })
    })

    it.each([
        ['allows the endpoint maximum', 200, 210, null],
        ['refuses a selection past it', 209, 210, 'Select up to 200 messages, or all of them'],
        ['allows every message, which sends no ids', 210, 210, null],
    ])('selectionLimitReason %s', (_, selected, total, reason) => {
        expect(selectionLimitReason(selected, total)).toEqual(reason)
    })

    it('sends a person without the flag to workflows and never requests the overview', async () => {
        await open('/messaging?tab=live', [])

        expect(router.values.location.pathname).toMatch(/\/workflows$/)
        expect(requests).toEqual([])
    })
})
