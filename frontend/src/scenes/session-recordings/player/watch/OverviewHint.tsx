import { useActions } from 'kea'

import { useFloatingContainer } from 'lib/hooks/useFloatingContainerContext'
import { ReplayHintPopover } from 'scenes/session-recordings/components/ReplayHintPopover'
import { playerSettingsLogic } from 'scenes/session-recordings/player/playerSettingsLogic'

export function OverviewHint({ anchor }: { anchor: HTMLElement | null }): JSX.Element {
    const { dismissOverviewHint } = useActions(playerSettingsLogic)
    const floatingContainer = useFloatingContainer()
    return (
        <ReplayHintPopover
            anchor={anchor}
            onDismiss={dismissOverviewHint}
            side="top"
            align="end"
            container={floatingContainer}
            compact
            dataAttr="watch-panel-overview-hint"
        >
            Session, person, device and experiment details are under Overview now.
        </ReplayHintPopover>
    )
}
