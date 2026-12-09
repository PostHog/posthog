import { MOCK_TEAM_ID } from 'lib/api.mock'

import { expectLogic } from 'kea-test-utils'

import {
    claimLogoutScopedStorage,
    clearLogoutScopedStorage,
    readLogoutScoped,
    writeLogoutScoped,
} from 'lib/utils/logoutScopedStorage'

import { initKeaTests } from '~/test/init'
import { AccessControlLevel, AccessControlResourceType, AppContext } from '~/types'

import { metricsNamesRetrieve, metricsOverviewRetrieve } from '../generated/api'
import type { _MetricsOverviewResponseApi } from '../generated/api.schemas'
import { metricsSceneLogic } from '../metricsSceneLogic'
import { metricNamePickerLogic } from './metricNamePickerLogic'
import { metricsOverviewLogic } from './metricsOverviewLogic'
import { metricsViewerLogic } from './metricsViewerLogic'

jest.mock('../generated/api', () => ({
    metricsAttributeValuesRetrieve: jest.fn(),
    metricsAttributesRetrieve: jest.fn(),
    metricsCharacterizeCreate: jest.fn(),
    metricsHasMetricsRetrieve: jest.fn(),
    metricsOverviewRetrieve: jest.fn(),
    metricsQueryCreate: jest.fn(),
    metricsSamplesCreate: jest.fn(),
    metricsNamesRetrieve: jest.fn(),
}))

const OVERVIEW_FIXTURE: _MetricsOverviewResponseApi = {
    last_seen: '2026-08-21T10:00:00+00:00',
    metric_names: 3,
    series: 4,
    lookback_seconds: 86400,
    services: [
        { service_name: 'api', metric_names: 2, series: 3, last_seen: '2026-08-21T10:00:00+00:00' },
        { service_name: 'worker', metric_names: 1, series: 1, last_seen: '2026-08-21T09:00:00+00:00' },
    ],
}

describe('metricsOverviewLogic', () => {
    let logic: ReturnType<typeof metricsOverviewLogic.build>

    beforeEach(() => {
        window.POSTHOG_APP_CONTEXT = {
            ...window.POSTHOG_APP_CONTEXT,
            resource_access_control: {
                ...window.POSTHOG_APP_CONTEXT?.resource_access_control,
                [AccessControlResourceType.Metrics]: AccessControlLevel.Viewer,
            },
        } as AppContext
        initKeaTests()
        jest.mocked(metricsOverviewRetrieve).mockReset()
        jest.mocked(metricsOverviewRetrieve).mockResolvedValue(OVERVIEW_FIXTURE as any)
        // The name picker mounts alongside the viewer logic and loads on mount.
        jest.mocked(metricsNamesRetrieve).mockResolvedValue({ results: [] } as any)
    })

    afterEach(() => {
        logic?.unmount()
        window.localStorage.clear()
    })

    it('loads the overview on mount', async () => {
        logic = metricsOverviewLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadOverviewSuccess']).toMatchValues({
            overview: OVERVIEW_FIXTURE,
        })
    })

    it.each([
        ['shows the last overview of the same team', MOCK_TEAM_ID, OVERVIEW_FIXTURE],
        ['hides the last overview of another team', MOCK_TEAM_ID + 1, null],
    ])('%s while the first load runs', async (_name, storedTeamId, expected) => {
        writeLogoutScoped(`metrics-overview:${storedTeamId}`, OVERVIEW_FIXTURE)
        jest.mocked(metricsOverviewRetrieve).mockReturnValue(new Promise(() => {}))
        logic = metricsOverviewLogic()
        logic.mount()

        await expectLogic(logic).toMatchValues({ overview: null, overviewLoading: true, shownOverview: expected })
    })

    it('stores a loaded overview for the next visit until logout', async () => {
        logic = metricsOverviewLogic()
        logic.mount()
        await expectLogic(logic).toDispatchActions(['loadOverviewSuccess'])

        expect(readLogoutScoped(`metrics-overview:${MOCK_TEAM_ID}`)).toEqual(OVERVIEW_FIXTURE)

        window.localStorage.setItem('unrelated-key', 'kept')
        clearLogoutScopedStorage()
        expect(readLogoutScoped(`metrics-overview:${MOCK_TEAM_ID}`)).toBeNull()
        expect(window.localStorage.getItem('unrelated-key')).toEqual('kept')
    })

    it('drops the stored overview when a different user loads, and keeps it for the same user', () => {
        claimLogoutScopedStorage('user-a')
        writeLogoutScoped(`metrics-overview:${MOCK_TEAM_ID}`, OVERVIEW_FIXTURE)

        claimLogoutScopedStorage('user-a')
        expect(readLogoutScoped(`metrics-overview:${MOCK_TEAM_ID}`)).toEqual(OVERVIEW_FIXTURE)

        claimLogoutScopedStorage('user-b')
        expect(readLogoutScoped(`metrics-overview:${MOCK_TEAM_ID}`)).toBeNull()
    })

    it('flags a failed load and clears the flag when a retry succeeds', async () => {
        jest.mocked(metricsOverviewRetrieve).mockRejectedValueOnce(new Error('network down'))
        logic = metricsOverviewLogic()
        logic.mount()

        await expectLogic(logic).toDispatchActions(['loadOverviewFailure']).toMatchValues({
            overview: null,
            overviewLoadFailed: true,
        })

        await expectLogic(logic, () => {
            logic.actions.loadOverview()
        })
            .toDispatchActions(['loadOverviewSuccess'])
            .toMatchValues({ overview: OVERVIEW_FIXTURE, overviewLoadFailed: false })
    })

    // The row click is the overview -> viewer handoff. Asserting the chip alone is not
    // enough: the viewer drops filter values it cannot send, so a chip can render while
    // the query goes out unfiltered. These assert `queryFilters` — what actually reaches
    // the API — including the "unknown" row, whose service_name is empty.
    it.each([
        ['a named service', 'api', { key: 'service_name', op: 'eq', value: 'api' }, ['api']],
        ['the unknown service', '', { key: 'service_name', op: 'regex', value: '^$' }, ['']],
    ])(
        'viewService sends a service filter for %s, scopes the picker, and opens the viewer',
        async (_name, serviceName, expected, pickerServices) => {
            logic = metricsOverviewLogic()
            logic.mount()

            await expectLogic(logic, () => {
                logic.actions.viewService(serviceName as string)
            }).toDispatchActions([
                metricsViewerLogic.actionTypes.setFilterGroup,
                metricsSceneLogic.actionTypes.setActiveTab,
            ])

            expect(metricsSceneLogic.values.activeTab).toBe('viewer')
            expect(metricsViewerLogic.values.queryFilters).toEqual([expected])
            // The viewer's metric picker offers only the metrics that this service
            // reports, not every metric in the project.
            expect(metricNamePickerLogic.values.services).toEqual(pickerServices)
        }
    )
})
