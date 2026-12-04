import posthog from 'posthog-js'

import { useDashboard } from '../dashboard/core/dashboardContext'
import type { SavedPanel } from '../panels/core/panelSchema'
import { findPanel } from '../panels/core/panelSpec'
import type { TileEditControl } from './core/EditTileButton'

/** What a tile's Edit button needs, or undefined when the tile's panel type has no editor. */
export function useTileEditControl(id: string, panel: SavedPanel): TileEditControl | undefined {
    const { panels, disabledReasonFor, showEditor } = useDashboard()
    if (!findPanel(panels, panel.type)?.Editor) {
        return undefined
    }
    return {
        open: () => {
            // pinned: analytics event and property names. Renaming them breaks the insights that read them.
            posthog.capture('dashboard v2 tile editor opened', { panel_type: panel.type })
            showEditor(id)
        },
        disabledReason: disabledReasonFor('setPanelConfig'),
    }
}
