import { ApiConfig } from 'lib/api'

import { AccessControlLevel } from '~/types'

import { dashboardV2BoardsRetrieve, dashboardV2BoardsUpdate } from 'products/dashboards/frontend/generated/api'
import type { BoardDetailApi } from 'products/dashboards/frontend/generated/api.schemas'

import type { DashboardDocument } from '../document/dashboardTypes'

/** The API types `spec` as any object. Callers check it with `isDashboardDocument` before they use it. */
export type Board = Omit<BoardDetailApi, 'spec'> & { spec: DashboardDocument }

/** The API types `user_access_level` as any string; anything that isn't a known level counts as unknown. */
export function accessLevelOf(level: string | null | undefined): AccessControlLevel | undefined {
    return Object.values<string>(AccessControlLevel).includes(level ?? '') ? (level as AccessControlLevel) : undefined
}

export function projectId(): string {
    return String(ApiConfig.getCurrentProjectId())
}

export async function getBoard(uid: string): Promise<Board> {
    return (await dashboardV2BoardsRetrieve(projectId(), uid)) as Board
}

/** Rejects with a 409 `ApiError` when the board is no longer at `baseVersion`. */
export async function updateBoard(uid: string, spec: DashboardDocument, baseVersion: number): Promise<Board> {
    return (await dashboardV2BoardsUpdate(projectId(), uid, { spec, base_version: baseVersion })) as Board
}
