import { expectLogic } from 'kea-test-utils'

import { initKeaTests } from '~/test/init'

import { PlatformAlertConfigurationApi } from '../generated/api.schemas'
import { SourceKindAlertsLogicProps, alertsForScope, sourceKindAlertsLogic } from './sourceKindAlertsLogic'

jest.mock('lib/lemon-ui/LemonToast/LemonToast', () => ({
    lemonToast: { success: jest.fn(), error: jest.fn() },
}))
jest.mock('products/alerts_platform/frontend/generated/api', () => ({
    platformAlertsList: jest.fn(),
    platformAlertsDestroy: jest.fn(),
    platformAlertsPartialUpdate: jest.fn(),
}))

const platformApi = jest.requireMock('products/alerts_platform/frontend/generated/api')

const PROPS: SourceKindAlertsLogicProps = {
    sourceKind: 'warehouse_source',
    watchedIdsKey: 'source_ids',
    analyticsNoun: 'warehouse alert',
}

function alert(id: string, overrides: Record<string, unknown> = {}): PlatformAlertConfigurationApi {
    return {
        id,
        name: `Alert ${id}`,
        enabled: true,
        source_kind: 'warehouse_source',
        source_config: { source_ids: [] },
        created_by: { uuid: 'user-a' },
        ...overrides,
    } as unknown as PlatformAlertConfigurationApi
}

const ALERTS = [
    alert('1', { name: 'Stripe failures' }),
    alert('2', { name: 'Paused one', enabled: false }),
    alert('3', { name: 'Other', created_by: { uuid: 'user-b' }, source_config: { source_ids: ['s1'] } }),
]

describe('sourceKindAlertsLogic', () => {
    beforeEach(() => {
        jest.clearAllMocks()
        initKeaTests()
        platformApi.platformAlertsList.mockResolvedValue({ count: 3, next: null, results: ALERTS })
        platformApi.platformAlertsPartialUpdate.mockResolvedValue({})
    })

    it.each([
        ['hides paused alerts by default', {}, ['1', '3'], 1],
        ['shows paused alerts on request', { showPaused: true }, ['1', '2', '3'], 0],
        ['matches the name without case', { search: 'STRIPE' }, ['1'], 0],
        ['matches a watched source id when it has no label', { search: 's1' }, ['3'], 0],
        ['filters by creator', { createdBy: 'user-b' }, ['3'], 0],
        ['counts a matching paused alert as hidden', { search: 'paused' }, [], 1],
    ])('%s', async (_, filters, expectedIds, hidden) => {
        const logic = sourceKindAlertsLogic(PROPS)
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.setFilters(filters)

        expect(logic.values.filteredAlerts.map((a) => a.id)).toEqual(expectedIds)
        expect(logic.values.hiddenAlertCount).toEqual(hidden)
    })

    it('resets the filters', async () => {
        const logic = sourceKindAlertsLogic(PROPS)
        logic.mount()
        logic.actions.setFilters({ search: 'x', showPaused: true, createdBy: 'user-a' })
        logic.actions.resetFilters()

        expect(logic.values.filters).toEqual({ search: '', createdBy: null, showPaused: false })
    })

    it('pauses an alert with only the enabled flag and reloads the list', async () => {
        const logic = sourceKindAlertsLogic(PROPS)
        logic.mount()
        await expectLogic(logic).toFinishAllListeners()
        logic.actions.toggleAlertEnabled(ALERTS[0], false)
        await expectLogic(logic).toFinishAllListeners()

        expect(platformApi.platformAlertsPartialUpdate).toHaveBeenCalledWith(expect.any(String), '1', {
            source_kind: 'warehouse_source',
            enabled: false,
        })
        expect(platformApi.platformAlertsList).toHaveBeenCalledTimes(2)
        expect(logic.values.togglingAlertId).toBeNull()
    })

    it('asks only for the alerts of its kind, and reads every page', async () => {
        platformApi.platformAlertsList
            .mockResolvedValueOnce({ count: 2, next: 'page-2', results: [alert('on-page-1')] })
            .mockResolvedValueOnce({ count: 2, next: null, results: [alert('on-page-2')] })
        const logic = sourceKindAlertsLogic(PROPS)

        await expectLogic(logic, () => {
            logic.mount()
        }).toFinishAllListeners()

        expect(platformApi.platformAlertsList).toHaveBeenCalledWith(
            expect.any(String),
            expect.objectContaining({ source_kind: 'warehouse_source', offset: 0 })
        )
        expect(logic.values.alerts?.map((a) => a.id)).toEqual(['on-page-1', 'on-page-2'])
    })

    it.each([
        ['a flag-gated 403 as not available', { status: 403, code: 'feature_flag_required' }, true, false],
        ['an access-denied 403 as a failure', { status: 403, code: 'permission_denied' }, false, true],
        ['a server error as a failure', { status: 500 }, false, true],
    ])('treats %s', async (_, error, unavailable, failed) => {
        platformApi.platformAlertsList.mockRejectedValue(error)
        const logic = sourceKindAlertsLogic(PROPS)

        await expectLogic(logic, () => {
            logic.mount()
        }).toFinishAllListeners()

        expect(logic.values).toMatchObject({ alertsUnavailable: unavailable, alertsFailed: failed })
    })

    it.each([
        ['every alert of the kind with no target', undefined, ['all', 'scoped', 'other-source']],
        ['alerts that watch every source or this one', 'source-a', ['all', 'scoped']],
        ['only alerts that watch every source for an unwatched source', 'source-c', ['all']],
    ])('lists %s', (_, targetId, expectedIds) => {
        const alerts = [
            alert('all'),
            alert('scoped', { source_config: { source_ids: ['source-a', 'source-b'] } }),
            alert('other-source', { source_config: { source_ids: ['source-b'] } }),
            alert('logs', { source_kind: 'logs', source_config: {} }),
            alert('destination', { source_kind: 'warehouse_destination', source_config: {} }),
        ]

        expect(alertsForScope(alerts, { ...PROPS, targetId }).map((a) => a.id)).toEqual(expectedIds)
    })
})
