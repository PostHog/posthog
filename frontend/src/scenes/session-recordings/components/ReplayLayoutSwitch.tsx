import { useActions, useValues } from 'kea'

import { Tabs, TabsList, TabsTrigger } from '@posthog/quill'

import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'
import { ReplayLayout, STAFF_REPLAY_LAYOUTS } from 'scenes/session-recordings/playlist/replayLayout'

const STAFF_REPLAY_LAYOUT_LABELS: Partial<Record<ReplayLayout, string>> = {
    classic: 'Legacy',
    compact: 'Compact',
    youtube: 'YouTube',
}

export function ReplayLayoutSwitch(): JSX.Element | null {
    const { replayLayout, canOverrideLayout } = useValues(playerSettingsLogic)
    const { setStaffLayoutOverride, setPreferClassicReplayLayout } = useActions(playerSettingsLogic)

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

    if (replayLayout !== 'classic') {
        return null
    }

    return (
        <LemonButton
            type="secondary"
            size="small"
            onClick={() => setPreferClassicReplayLayout(false)}
            tooltip="The legacy layout can't be turned back on after you switch."
            data-attr="replay-layout-switch-new"
        >
            Switch to the new layout
        </LemonButton>
    )
}
