import { IconEllipsis } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuTrigger } from '@posthog/quill'

import { DROPDOWN_PARTS, MenuActionList } from '../../menu/MenuActionList'
import { useDashboardActions } from './useDashboardActions'

export function DashboardMenu(): JSX.Element | null {
    const actions = useDashboardActions()
    if (actions.length === 0) {
        return null
    }
    return (
        <DropdownMenu>
            <DropdownMenuTrigger
                render={
                    <Button size="icon-sm" tooltip="More" aria-label="More" data-attr="dashboard-v2-menu">
                        <IconEllipsis />
                    </Button>
                }
            />
            <DropdownMenuContent align="end">
                <MenuActionList actions={actions} parts={DROPDOWN_PARTS} />
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
