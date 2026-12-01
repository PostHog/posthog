import { router } from 'kea-router'
import { expectLogic } from 'kea-test-utils'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { useMocks } from '~/mocks/jest'
import { initKeaTests } from '~/test/init'
import { DashboardType } from '~/types'

import _dashboardJson from 'products/dashboards/frontend/__mocks__/dashboard.json'

import { projectHomepageLogic } from './projectHomepageLogic'

const dashboardJson = _dashboardJson as any as DashboardType

describe('projectHomepageLogic', () => {
    let logic: ReturnType<typeof projectHomepageLogic.build>

    beforeEach(() => {
        useMocks({
            get: {
                '/api/environments/:team_id/dashboards/1/': dashboardJson,
                '/api/environments/:team_id/insights/': { results: ['result from api'] },
                '/api/environments/:team_id/persons/': { results: ['result from api'] },
            },
        })
        initKeaTests()
        logic = projectHomepageLogic()
        logic.mount()
    })

    it('does not load recent insights onMount', async () => {
        await expectLogic(logic).toNotHaveDispatchedActions(['loadRecentInsights', 'loadRecentInsightsSuccess'])
    })

    it.each([
        ['today off', { [FEATURE_FLAGS.TODAY_RAIL_NAV]: false }, '/inbox/reports/report-1'],
        ['experiment flag unloaded', { [FEATURE_FLAGS.TODAY_RAIL_NAV]: true }, '/home/reports/report-1'],
        [
            'control',
            { [FEATURE_FLAGS.TODAY_RAIL_NAV]: true, [FEATURE_FLAGS.TODAY_REPORT_OPENS_INBOX]: 'control' },
            '/home/reports/report-1',
        ],
        [
            'test',
            { [FEATURE_FLAGS.TODAY_RAIL_NAV]: true, [FEATURE_FLAGS.TODAY_REPORT_OPENS_INBOX]: 'test' },
            '/inbox/reports/report-1',
        ],
    ])('waits for the flags before it leaves a Today report (%s)', async (_, flags, expectedPath) => {
        router.actions.push(urls.todayReport('report-1'), { link_source: 'today' })
        expect(router.values.location.pathname).toContain('/home/reports/report-1')

        featureFlagLogic.actions.setFeatureFlags([], flags)

        expect(router.values.location.pathname).toContain(expectedPath)
        expect(router.values.searchParams).toEqual({ link_source: 'today' })
    })

    it.each([
        ['report-1', '/inbox/reports/report-1'],
        ['sample-pr', '/home/reports/sample-pr'],
    ])('in the test variant, a visit to Today report %s lands on %s', async (reportId, expectedPath) => {
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            [FEATURE_FLAGS.TODAY_REPORT_OPENS_INBOX]: 'test',
        })

        router.actions.push(urls.todayReport(reportId), { link_source: 'today' })

        expect(router.values.location.pathname).toContain(expectedPath)
        expect(router.values.searchParams).toEqual({ link_source: 'today' })
    })

    it.each([
        [undefined, 'report-1', '/home/reports/report-1'],
        ['control', 'report-1', '/home/reports/report-1'],
        ['test', 'report-1', '/inbox/reports/report-1?link_source=today'],
        ['test', 'sample-pr', '/home/reports/sample-pr'],
    ])('with the experiment flag %s, the row for %s links to %s', async (variant, reportId, expectedUrl) => {
        featureFlagLogic.actions.setFeatureFlags([], {
            [FEATURE_FLAGS.TODAY_RAIL_NAV]: true,
            ...(variant ? { [FEATURE_FLAGS.TODAY_REPORT_OPENS_INBOX]: variant } : {}),
        })

        expect(logic.values.todayReportUrl(reportId)).toEqual(expectedUrl)
    })
})
