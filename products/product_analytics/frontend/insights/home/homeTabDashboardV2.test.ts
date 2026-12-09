import { validateDashboard } from 'products/dashboards_v2/frontend/dashboard/document/validateDashboard'
import { analyticsFilterKinds } from 'products/dashboards_v2/frontend/filters/analytics/analyticsFilterKinds'
import { createChartPanel } from 'products/dashboards_v2/frontend/panels/chart/createChartPanel'

import { getHomeTabDashboardV2, homeTabDashboardV2Enabled } from './homeTabDashboardV2'

describe('getHomeTabDashboardV2', () => {
    it('is a valid dashboards v2 document', () => {
        expect(validateDashboard(getHomeTabDashboardV2(), [createChartPanel({})], analyticsFilterKinds())).toEqual([])
    })

    it.each([
        { flags: ['product-analytics-home-tab-dashboard-v2', 'dashboard-v2', 'dashboard-v2-users'], enabled: true },
        { flags: ['product-analytics-home-tab-dashboard-v2'], enabled: false },
        { flags: ['product-analytics-home-tab-dashboard-v2', 'dashboard-v2'], enabled: false },
        { flags: ['dashboard-v2', 'dashboard-v2-users'], enabled: false },
    ])('draws Home with v2 only when the v2 query endpoint would answer: $flags', ({ flags, enabled }) => {
        expect(homeTabDashboardV2Enabled(Object.fromEntries(flags.map((flag) => [flag, true])))).toBe(enabled)
    })
})
