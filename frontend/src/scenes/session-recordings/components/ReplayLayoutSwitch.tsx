import { useActions, useValues } from 'kea'

import { ToggleGroup, ToggleGroupItem, cn } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'
import { ReplayLayout, STAFF_REPLAY_LAYOUTS } from 'scenes/session-recordings/playlist/replayLayout'
import { replayLayoutFeedbackLogic } from 'scenes/session-recordings/playlist/replayLayoutFeedbackLogic'

const STAFF_REPLAY_LAYOUT_LABELS: Partial<Record<ReplayLayout, string>> = {
    classic: 'Legacy',
    compact: 'Compact',
    youtube: 'YouTube',
}

const SELECTED_CLASS =
    'aria-pressed:border-(--primary) aria-pressed:bg-(--primary) aria-pressed:text-(--primary-foreground)'

export function ReplayLayoutSwitch(): JSX.Element | null {
    const { watchLayoutOffered, replayLayout, canOverrideLayout } = useValues(playerSettingsLogic)
    const { setStaffLayoutOverride } = useActions(playerSettingsLogic)
    const { switchLayout } = useActions(replayLayoutFeedbackLogic)
    const size = useFeatureFlag('TODAY_RAIL_NAV') ? 'default' : 'sm'
    const itemClass = cn(SELECTED_CLASS, size === 'sm' && 'text-xs')

    if (canOverrideLayout) {
        return (
            <ToggleGroup
                variant="outline"
                size={size}
                value={[replayLayout]}
                onValueChange={(value: string[]) => value[0] && setStaffLayoutOverride(value[0] as ReplayLayout)}
            >
                {STAFF_REPLAY_LAYOUTS.map((layout) => (
                    <ToggleGroupItem
                        key={layout}
                        value={layout}
                        className={itemClass}
                        data-attr={`replay-layout-override-${layout}`}
                    >
                        {STAFF_REPLAY_LAYOUT_LABELS[layout] ?? layout}
                    </ToggleGroupItem>
                ))}
            </ToggleGroup>
        )
    }

    if (!watchLayoutOffered) {
        return null
    }

    return (
        <ToggleGroup
            variant="outline"
            size={size}
            value={[replayLayout === 'classic' ? 'classic' : 'new']}
            onValueChange={(value: string[]) => value[0] && switchLayout(value[0] === 'classic', 'header_switch')}
        >
            <ToggleGroupItem value="new" className={itemClass} data-attr="replay-layout-switch-new">
                New layout
            </ToggleGroupItem>
            <ToggleGroupItem value="classic" className={itemClass} data-attr="replay-layout-switch-classic">
                Legacy
            </ToggleGroupItem>
        </ToggleGroup>
    )
}
