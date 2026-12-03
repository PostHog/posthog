import { validateDashboard } from 'products/dashboards_v2/frontend/dashboard/document/validateDashboard'
import { analyticsFilterKinds } from 'products/dashboards_v2/frontend/filters/analytics/analyticsFilterKinds'
import { createChartPanel } from 'products/dashboards_v2/frontend/panels/chart/createChartPanel'

import { getHomeTabDashboardV2 } from './homeTabDashboardV2'

describe('getHomeTabDashboardV2', () => {
    it('is a valid dashboards v2 document', () => {
        expect(validateDashboard(getHomeTabDashboardV2(), [createChartPanel({})], analyticsFilterKinds())).toEqual([])
    })
})
