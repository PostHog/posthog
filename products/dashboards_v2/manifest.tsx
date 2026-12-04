import { ActivityScope, ProductManifest } from '../../frontend/src/types'

export const manifest: ProductManifest = {
    name: 'Dashboards v2',
    scenes: {
        DashboardV2: {
            name: 'Dashboard v2',
            import: () => import('./frontend/scene/DashboardScene'),
            projectBased: true,
            activityScope: ActivityScope.DASHBOARD,
        },
        DashboardV2List: {
            name: 'Dashboards v2',
            import: () => import('./frontend/scene/BoardListScene'),
            projectBased: true,
        },
    },
    routes: {
        '/dashboards-v2': ['DashboardV2List', 'dashboardsV2'],
        '/dashboard-v2': ['DashboardV2', 'dashboardV2'],
        '/dashboard-v2/:uid': ['DashboardV2', 'dashboardV2'],
    },
    urls: {
        dashboardsV2: (): string => '/dashboards-v2',
        dashboardV2: (uid?: string): string => (uid ? `/dashboard-v2/${encodeURIComponent(uid)}` : '/dashboard-v2'),
    },
}
