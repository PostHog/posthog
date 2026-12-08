import { IconRedo, IconUndo } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { AddTileMenu } from '../../tiles/menu/AddTileMenu'
import { useDashboard } from '../core/dashboardContext'
import { AutoRefreshButton } from './AutoRefreshButton'
import { DashboardMenu } from './DashboardMenu'

export function DashboardActions(): JSX.Element {
    const { isBlank, history, refresh, isAbleTo, activeTab } = useDashboard()

    return (
        <div className="DashboardActions flex flex-wrap items-center gap-1">
            {!isBlank && refresh && <AutoRefreshButton {...refresh} />}
            {history && isAbleTo('undo') && (
                <>
                    <Button
                        size="icon-sm"
                        aria-label="Undo"
                        tooltip="Undo"
                        data-attr="dashboard-v2-undo"
                        disabledReason={history.canUndo ? undefined : 'Nothing to undo'}
                        onClick={history.onUndo}
                    >
                        <IconUndo />
                    </Button>
                    <Button
                        size="icon-sm"
                        aria-label="Redo"
                        tooltip="Redo"
                        data-attr="dashboard-v2-redo"
                        disabledReason={history.canRedo ? undefined : 'Nothing to redo'}
                        onClick={history.onRedo}
                    >
                        <IconRedo />
                    </Button>
                </>
            )}
            {isAbleTo('addTile') && <AddTileMenu gridId={activeTab.id} label="Add" variant="primary" />}
            {!isBlank && <DashboardMenu />}
        </div>
    )
}
