import { FileSystemEntry } from '~/queries/schema/schema-general'

import { homeObjectRows } from '../home/todayHomeObjects'
import { pinnedGroups } from './todayPinnedGroups'

const pin = (type: string, ref: string, href: string): FileSystemEntry => ({
    id: `${type}-${ref}`,
    path: `${type} ${ref}`,
    type,
    ref,
    href,
})

describe('pinnedGroups', () => {
    test('puts starred products first, then panes in rail order, keeps pin order, and puts pins of a pane that is off last', () => {
        const rows = homeObjectRows([
            pin('feature_flag', '1', '/feature_flags/1'),
            pin('insight', 'a', '/insights/a'),
            pin('person', 'p', '/person/p'),
            pin('error_tracking_issue', 'e', '/error_tracking/e'),
            pin('dashboard', '2', '/dashboard/2'),
            pin('session_recording_playlist', 'home', '/replay/home'),
        ])

        const groups = pinnedGroups(rows, ['people', 'pinned', 'analytics', 'release'], new Set(['/replay/home']))

        expect(groups.map((group) => [group.key, group.rows.map((row) => row.href)])).toEqual([
            ['products', ['/replay/home']],
            ['people', ['/person/p']],
            ['analytics', ['/insights/a', '/dashboard/2']],
            ['release', ['/feature_flags/1']],
            ['other', ['/error_tracking/e']],
        ])
    })
})
