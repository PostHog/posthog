import { ApiConfig } from 'lib/api'

import { dashboardV2BoardsCreate } from 'products/dashboards/frontend/generated/api'

import type { Dashboard } from '../document/dashboardTypes'
import { saveDashboard } from '../document/sharedPanels'

// So a hung request doesn't leave the person waiting, or a blank tab open, forever.
const BOARD_CREATION_TIMEOUT_MS = 30_000

/** Saves the dashboard as a new board and returns its uid. */
export async function createBoard(dashboard: Dashboard): Promise<string> {
    const { user_access_level: _, ...spec } = saveDashboard(dashboard)
    // Boards live on the root project, so a child environment's team id would 404.
    const board = await dashboardV2BoardsCreate(
        String(ApiConfig.getCurrentProjectId()),
        { spec },
        { signal: AbortSignal.timeout(BOARD_CREATION_TIMEOUT_MS) }
    )
    return board.uid
}
