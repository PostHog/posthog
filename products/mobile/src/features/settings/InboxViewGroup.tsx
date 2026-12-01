import type { ReactElement } from 'react'

import { track } from '@/lib/analytics'
import { type InboxView, useInboxViewStore } from './inboxViewStore'
import { SettingsGroup } from './SettingsGroup'
import { SettingsRadioRow } from './SettingsRadioRow'

export function InboxViewGroup(): ReactElement {
    const { view, setView } = useInboxViewStore()
    const choose = (next: InboxView): void => {
        if (next !== view) {
            track('mobile_inbox_view_changed', { view: next, previous_view: view })
            setView(next)
        }
    }

    return (
        <SettingsGroup title="Inbox view" description="Detailed adds a short description below each report title.">
            <SettingsRadioRow label="Compact" selected={view === 'compact'} onPress={() => choose('compact')} />
            <SettingsRadioRow label="Detailed" selected={view === 'detailed'} onPress={() => choose('detailed')} />
        </SettingsGroup>
    )
}
