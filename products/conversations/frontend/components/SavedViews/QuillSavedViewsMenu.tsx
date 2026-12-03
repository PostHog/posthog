import { useActions, useValues } from 'kea'

import { IconBookmark, IconChevronDown, IconX } from '@posthog/icons'
import {
    Button,
    ButtonGroup,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { getAccessControlDisabledReason } from 'lib/utils/accessControlUtils'

import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { supportTicketsSceneLogic } from '../../scenes/tickets/supportTicketsSceneLogic'
import { SavedViewsModal } from './SavedViewsModal'
import { type TicketViewsLogicProps, ticketViewsLogic } from './ticketViewsLogic'

export function QuillSavedViewsMenu({ id }: TicketViewsLogicProps): JSX.Element {
    const { favoriteViews, viewsLoading } = useValues(ticketViewsLogic({ id }))
    const { openModal, openSaveModal, loadView, loadViews } = useActions(ticketViewsLogic({ id }))
    const { activeView } = useValues(supportTicketsSceneLogic)
    const { resetFilters } = useActions(supportTicketsSceneLogic)
    const editDisabledReason =
        getAccessControlDisabledReason(AccessControlResourceType.Ticket, AccessControlLevel.Editor) ?? undefined

    const menu = (
        <DropdownMenu onOpenChange={(open) => open && loadViews()}>
            <DropdownMenuTrigger
                render={
                    <Button
                        variant="outline"
                        aria-pressed={!!activeView}
                        tooltip={activeView ? `Viewing "${activeView.name}"` : undefined}
                        data-attr="tickets-saved-views"
                    />
                }
            >
                <IconBookmark />
                {activeView ? <span className="max-w-50 truncate">{activeView.name}</span> : 'Saved views'}
                <IconChevronDown />
            </DropdownMenuTrigger>
            <DropdownMenuContent align="start" className="min-w-56">
                <DropdownMenuGroup>
                    <DropdownMenuLabel>Favorites</DropdownMenuLabel>
                    {favoriteViews.length ? (
                        favoriteViews.map((view) => (
                            <DropdownMenuItem key={view.id} onClick={() => loadView(view)}>
                                {view.name}
                            </DropdownMenuItem>
                        ))
                    ) : (
                        <DropdownMenuItem disabledReason="Favorite a view to see it here">
                            {viewsLoading ? 'Loading…' : 'No favorite views yet'}
                        </DropdownMenuItem>
                    )}
                </DropdownMenuGroup>
                <DropdownMenuSeparator />
                <DropdownMenuItem
                    onClick={openSaveModal}
                    disabledReason={editDisabledReason}
                    data-attr="tickets-save-current-view"
                >
                    Save current view
                </DropdownMenuItem>
                <DropdownMenuItem onClick={openModal}>All saved views</DropdownMenuItem>
            </DropdownMenuContent>
        </DropdownMenu>
    )

    return (
        <>
            {activeView ? (
                <ButtonGroup>
                    {menu}
                    <Button
                        variant="outline"
                        size="icon"
                        aria-label="Clear view and reset filters"
                        tooltip="Clear view and reset filters"
                        onClick={resetFilters}
                    >
                        <IconX />
                    </Button>
                </ButtonGroup>
            ) : (
                menu
            )}
            <SavedViewsModal id={id} />
        </>
    )
}
