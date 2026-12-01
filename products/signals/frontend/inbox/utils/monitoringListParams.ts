/** pinned: values of the list API's `connected` param, also stored in the user's saved scope. */
export type MonitoringConnection = 'assigned' | 'suggested_reviewer'
export const MONITORING_CONNECTIONS: MonitoringConnection[] = ['assigned', 'suggested_reviewer']

export interface MonitoringScope {
    everyone: boolean
    connections: MonitoringConnection[]
}

export const DEFAULT_MONITORING_SCOPE: MonitoringScope = { everyone: false, connections: MONITORING_CONNECTIONS }

const MONITORING_PAGE_LIMIT = 100

export function monitoringListParams(
    scope: MonitoringScope,
    offset = 0
): { view: string; connected?: string; limit: number; offset: number; include_source_metadata: boolean } {
    return {
        view: 'monitoring_recent',
        ...(scope.everyone ? {} : { connected: scope.connections.join(',') }),
        limit: MONITORING_PAGE_LIMIT,
        offset,
        include_source_metadata: false,
    }
}
