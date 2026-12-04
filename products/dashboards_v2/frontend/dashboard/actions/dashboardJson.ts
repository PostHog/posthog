import { copyToClipboard } from 'lib/utils/copyToClipboard'
import { downloadFile } from 'lib/utils/dom'
import { slugify } from 'lib/utils/strings'

import type { MenuAction } from '../../menu/menuAction'
import type { Dashboard, DashboardDocument } from '../document/dashboardTypes'
import { isSectionPanel } from '../document/dashboardTypes'
import { saveDashboard } from '../document/sharedPanels'
import { everyTile, findTile } from '../document/tileTree'

// The filters stay, because the tile's queries may read their values.
export function tileDocument(dashboard: Dashboard, id: string): DashboardDocument | null {
    const tile = findTile(dashboard, id)
    if (!tile) {
        return null
    }
    const title = isSectionPanel(tile.panel) ? tile.panel.title : tile.panel.title || dashboard.title
    // A tab and a tile can't share an id, and a tile may already be called `main`.
    const tileIds = new Set(everyTile([tile]).map((each) => each.id))
    let tabId = 'main'
    while (tileIds.has(tabId)) {
        tabId += '-tab'
    }
    return exportDocument({
        ...dashboard,
        title,
        description: undefined,
        tabs: [{ id: tabId, title: 'Main', tiles: [{ ...tile, place: { ...tile.place, x: 0, y: 0 } }] }],
    })
}

/** The viewer's access level is theirs, not the board's, so it stays out of a file someone else imports. */
export function exportDocument(dashboard: Dashboard): DashboardDocument {
    const { user_access_level: _, ...rest } = saveDashboard(dashboard)
    return rest
}

/** `.json` entries for the `copy` and `download` submenus that `exportActions` builds. */
export function jsonEntries({
    dataAttrPrefix,
    section,
    document,
}: {
    dataAttrPrefix: string
    section: string
    /** Built only when picked, so the menu doesn't serialize the board on every render. */
    document: () => DashboardDocument | null
}): { copy: MenuAction[]; download: MenuAction[] } {
    const entry = (kind: 'copy' | 'download', onSelect: (doc: DashboardDocument) => void): MenuAction => ({
        key: 'json',
        label: '.json',
        section,
        dataAttr: `${dataAttrPrefix}-${kind}-json`,
        disabledReason: null,
        onSelect: () => {
            const doc = document()
            if (doc) {
                onSelect(doc)
            }
        },
    })
    return {
        copy: [entry('copy', (doc) => void copyToClipboard(JSON.stringify(doc, null, 2), 'JSON'))],
        download: [
            entry('download', (doc) => {
                const name = `${slugify(doc.title) || 'dashboard'}.json`
                downloadFile(new File([JSON.stringify(doc, null, 2)], name, { type: 'application/json' }))
            }),
        ],
    }
}
