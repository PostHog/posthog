import { useActions, useValues } from 'kea'

import { Tabs, TabsList, TabsTrigger } from '@posthog/quill'

import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'
import { ReplayLayout, STAFF_REPLAY_LAYOUTS } from 'scenes/session-recordings/playlist/replayLayout'
import { replayLayoutFeedbackLogic } from 'scenes/session-recordings/playlist/replayLayoutFeedbackLogic'

const STAFF_REPLAY_LAYOUT_LABELS: Partial<Record<ReplayLayout, string>> = {
    classic: 'Legacy',
    compact: 'Compact',
    youtube: 'YouTube',
}

export function ReplayLayoutSwitch(): JSX.Element | null {
    const { watchLayoutOffered, replayLayout, canOverrideLayout } = useValues(playerSettingsLogic)
    const { setStaffLayoutOverride } = useActions(playerSettingsLogic)
    const { switchLayout } = useActions(replayLayoutFeedbackLogic)

    if (canOverrideLayout) {
        return (
            <Tabs
                data-quill
                value={replayLayout}
                onValueChange={(value) => setStaffLayoutOverride(value as ReplayLayout)}
            >
                <TabsList>
                    {STAFF_REPLAY_LAYOUTS.map((layout) => (
                        <TabsTrigger
                            key={layout}
                            value={layout}
                            className="text-xs"
                            data-attr={`replay-layout-override-${layout}`}
                        >
                            {STAFF_REPLAY_LAYOUT_LABELS[layout] ?? layout}
                        </TabsTrigger>
                    ))}
                </TabsList>
            </Tabs>
        )
    }

    if (!watchLayoutOffered) {
        return null
    }

    return (
        <Tabs
            data-quill
            value={replayLayout === 'classic' ? 'classic' : 'new'}
            onValueChange={(value) => switchLayout(value === 'classic', 'header_switch')}
        >
            <TabsList>
                <TabsTrigger value="new" className="text-xs" data-attr="replay-layout-switch-new">
                    New layout
                </TabsTrigger>
                <TabsTrigger value="classic" className="text-xs" data-attr="replay-layout-switch-classic">
                    Legacy
                </TabsTrigger>
            </TabsList>
        </Tabs>
    )
}
