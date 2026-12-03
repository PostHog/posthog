import type { FeatureFlagType } from '~/types'

const STATUS_LABEL: Record<string, string> = {
    synced: 'Replica',
    pending: 'Replica, syncing',
    failed: 'Replica, sync failed',
    detached: 'Detached replica',
}

/** How the flag in a project relates to the flag on this page: its source, one of its replicas, or neither. */
export function replicationRoleInProject(
    flag: Pick<FeatureFlagType, 'replication' | 'replica_of'>,
    teamId: number | null,
    currentTeamId: number | null
): string | null {
    if (teamId === null) {
        return null
    }
    if (teamId === currentTeamId) {
        if (flag.replica_of) {
            return 'Replica'
        }
        return flag.replication?.length ? 'Source' : null
    }
    if (flag.replica_of?.project_id === teamId) {
        return 'Source'
    }
    const target = flag.replication?.find((item) => item.project_id === teamId)
    return target ? (STATUS_LABEL[target.status] ?? 'Replica') : null
}
