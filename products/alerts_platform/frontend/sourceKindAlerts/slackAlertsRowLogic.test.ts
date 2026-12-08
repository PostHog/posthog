import { expectLogic } from 'kea-test-utils'

import { integrationsLogic } from 'lib/integrations/integrationsLogic'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { IntegrationType } from '~/types'

import { PlatformAlertConfigurationApi } from '../generated/api.schemas'
import { SlackAlertsRowLogicProps, slackAlertsRowLogic, summarizeDestinations } from './slackAlertsRowLogic'

jest.mock('@posthog/quill', () => ({ toast: { success: jest.fn(), error: jest.fn() } }))
jest.mock('products/alerts_platform/frontend/generated/api', () => ({
    platformAlertsList: jest.fn(),
    platformAlertsCreate: jest.fn(),
    platformAlertsDestroy: jest.fn(),
    platformAlertsDestinationsCreate: jest.fn(),
    platformAlertsDestinationsList: jest.fn(),
}))

const platformApi = jest.requireMock('products/alerts_platform/frontend/generated/api')
const { toast } = jest.requireMock('@posthog/quill')

const PROPS: SlackAlertsRowLogicProps = {
    sourceKind: 'warehouse_source',
    watchedIdsKey: 'source_ids',
    analyticsNoun: 'warehouse alert',
    groupingKey: 'source_id',
    allItemsLabel: 'All sources',
}

const SLACK = { id: 7, kind: 'slack' } as IntegrationType
let projectIntegrations: IntegrationType[] = [SLACK]

function alert(id: string, overrides: Record<string, unknown> = {}): PlatformAlertConfigurationApi {
    return {
        id,
        name: `Alert ${id}`,
        enabled: true,
        state: 'not_firing',
        alerts: [],
        source_kind: 'warehouse_source',
        source_config: {},
        destination_types: ['slack'],
        ...overrides,
    } as unknown as PlatformAlertConfigurationApi
}

async function mountWith(
    alerts: PlatformAlertConfigurationApi[],
    slackIntegrations: IntegrationType[] = [SLACK]
): Promise<ReturnType<typeof slackAlertsRowLogic>> {
    platformApi.platformAlertsList.mockResolvedValue({ count: alerts.length, next: null, results: alerts })
    projectIntegrations = slackIntegrations
    integrationsLogic.mount()
    await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])
    const logic = slackAlertsRowLogic(PROPS)
    logic.mount()
    await expectLogic(logic).toFinishAllListeners()
    return logic
}

describe('slackAlertsRowLogic', () => {
    beforeEach(() => {
        jest.clearAllMocks()
        initKeaTests()
        projectIntegrations = [SLACK]
        useMocks({ get: { '/api/projects/:team_id/integrations/': () => [200, { results: projectIntegrations }] } })
        platformApi.platformAlertsDestinationsList.mockImplementation(async (_: string, id: string) => [
            { type: 'slack', slack_channel_id: `C${id}`, slack_channel_name: `chan-${id}` },
        ])
    })

    it.each([
        ['asks to connect Slack when there is no workspace and no alert', [], [], 'no_slack'],
        [
            'offers set up when Slack is connected and no alert is enabled',
            [alert('1', { enabled: false })],
            [SLACK],
            'not_set_up',
        ],
        [
            'reports all failures when one alert watches everything',
            [alert('1'), alert('2', { source_config: { source_ids: ['s'] } })],
            [SLACK],
            'all',
        ],
        [
            'reports some failures when every alert is scoped',
            [alert('1', { source_config: { tags: ['finance'] } })],
            [SLACK],
            'some',
        ],
        [
            'reports an alert that is not sending first',
            [alert('1'), alert('2', { alerts: [{ state: 'broken' }] })],
            [SLACK],
            'not_sending',
        ],
    ])('%s', async (_, alerts, integrations, expected) => {
        const logic = await mountWith(alerts as PlatformAlertConfigurationApi[], integrations as IntegrationType[])

        expect(logic.values.rowState).toEqual(expected)
    })

    it('reports a load error', async () => {
        platformApi.platformAlertsList.mockRejectedValue(new Error('boom'))
        integrationsLogic.mount()
        await expectLogic(integrationsLogic).toDispatchActions(['loadIntegrationsSuccess'])
        const logic = slackAlertsRowLogic(PROPS)
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()

        expect(logic.values.rowState).toEqual('error')
    })

    it('names the channels of the alerts that watch everything, without paused ones', async () => {
        const logic = await mountWith([
            alert('1', { destination_types: ['webhook', 'slack'] }),
            alert('2', { enabled: false }),
            alert('3', { source_config: { source_ids: ['s'] } }),
            alert('4'),
        ])

        expect(logic.values.destinationSummary).toEqual('#chan-1, #chan-4 +1')
    })

    it('collapses destinations past two into a count', () => {
        expect(summarizeDestinations(['#a', '#b', '#c', 'Webhook', '#a'])).toEqual('#a, #b +2')
    })

    it('creates an alert for every item and adds the channel to it', async () => {
        platformApi.platformAlertsCreate.mockResolvedValue({ id: 'new' })
        platformApi.platformAlertsDestinationsCreate.mockResolvedValue({})
        const logic = await mountWith([])

        logic.actions.openSetUp()
        logic.actions.setSetUpChannel('C123|#data-alerts')
        logic.actions.submitSetUp()
        await expectLogic(logic).toFinishAllListeners()

        expect(platformApi.platformAlertsCreate).toHaveBeenCalledWith(
            expect.any(String),
            expect.objectContaining({
                source_kind: 'warehouse_source',
                name: 'All sources → #data-alerts',
                source_config: {},
                grouping: { mode: 'by_result_labels', keys: ['source_id'], max_instances: 25 },
            })
        )
        expect(platformApi.platformAlertsDestinationsCreate).toHaveBeenCalledWith(expect.any(String), 'new', {
            type: 'slack',
            slack_workspace_id: 7,
            slack_channel_id: 'C123',
            slack_channel_name: 'data-alerts',
        })
        expect(toast.success).toHaveBeenCalledWith({ title: 'Failures now go to #data-alerts' })
        expect(logic.values.setUpOpen).toBe(false)
    })

    it('deletes the new alert when its channel cannot be added', async () => {
        platformApi.platformAlertsCreate.mockResolvedValue({ id: 'new' })
        platformApi.platformAlertsDestinationsCreate.mockRejectedValue(new Error('not in channel'))
        const logic = await mountWith([])

        logic.actions.openSetUp()
        logic.actions.setSetUpChannel('C123|#data-alerts')
        logic.actions.submitSetUp()
        await expectLogic(logic).toFinishAllListeners()

        expect(platformApi.platformAlertsDestroy).toHaveBeenCalledWith(expect.any(String), 'new')
        expect(toast.error).toHaveBeenCalled()
        expect(logic.values.setUpOpen).toBe(true)
    })
})
