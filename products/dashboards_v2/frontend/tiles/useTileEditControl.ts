import posthog from 'posthog-js'

import { useDashboard } from '../dashboard/core/dashboardContext'
import type { SavedPanel } from '../panels/core/panelSchema'
import { findPanel } from '../panels/core/panelSpec'
import type { TileEditControl } from './core/EditTileButton'

export function useTileEditControl(id: string, panel: SavedPanel): TileEditControl | undefined {
    const { panels, disabledReasonFor, showEditor } = useDashboard()
    const definition = findPanel(panels, panel.type)
    // An editor renders nothing for settings that are not valid, so the button would open an empty panel.
    if (!definition?.Editor || definition.configError(panel.config)) {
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
