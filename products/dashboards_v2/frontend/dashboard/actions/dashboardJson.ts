import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { downloadFile } from 'lib/utils/dom'
import { slugify } from 'lib/utils/strings'

import type { MenuAction } from '../../menu/menuAction'
import type { Dashboard, DashboardDocument } from '../document/dashboardTypes'
import { isSectionPanel } from '../document/dashboardTypes'
import { saveDashboard } from '../document/sharedPanels'
import { findTile } from '../document/tileTree'

// The filters stay, because the tile's queries may read their values.
export function tileDocument(dashboard: Dashboard, id: string): DashboardDocument | null {
    const tile = findTile(dashboard, id)
    if (!tile) {
        return null
    }
    const title = isSectionPanel(tile.panel) ? tile.panel.title : tile.panel.title || dashboard.title
    return exportDocument({
        ...dashboard,
        title,
        description: undefined,
        tabs: [{ id: 'main', title: 'Main', tiles: [{ ...tile, place: { ...tile.place, x: 0, y: 0 } }] }],
    })
}

/** The viewer's access level is theirs, not the board's, so it stays out of a file someone else imports. */
export function exportDocument(dashboard: Dashboard): DashboardDocument {
    const { user_access_level: _, ...rest } = saveDashboard(dashboard)
    return rest
}

export function jsonActions({
    dataAttrPrefix,
    document,
}: {
    dataAttrPrefix: string
    /** Built only when picked, so the menu doesn't serialize the board on every render. */
    document: () => DashboardDocument | null
}): MenuAction[] {
    return [
        {
            key: 'copy-json',
            label: 'Copy as JSON',
            dataAttr: `${dataAttrPrefix}-copy-json`,
            group: 'view',
            disabledReason: null,
            onSelect: () => {
                const doc = document()
                if (doc) {
                    void copyToClipboard(JSON.stringify(doc, null, 2), 'JSON')
                }
            },
        },
        {
            key: 'download-json',
            label: 'Download as JSON',
            dataAttr: `${dataAttrPrefix}-download-json`,
            group: 'view',
            disabledReason: null,
            onSelect: () => {
                const doc = document()
                if (doc) {
                    const name = `${slugify(doc.title) || 'dashboard'}.json`
                    downloadFile(new File([JSON.stringify(doc, null, 2)], name, { type: 'application/json' }))
                }
            },
        },
    ]
}
