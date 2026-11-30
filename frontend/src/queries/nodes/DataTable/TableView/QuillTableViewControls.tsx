import { useActions, useValues } from 'kea'

import { IconChevronDown, IconDownload, IconGlobe, IconPencil, IconPlus, IconTrash, IconUser } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { promptToRenameView } from './promptToRenameView'
import { tableViewLogic } from './tableViewLogic'

/**
 * The quill view picker of the query table. A quill menu row cannot both apply a view and open its own menu,
 * so renaming and deleting act on the current view, in the group after the list of views.
 */
export function QuillTableViewControls(): JSX.Element {
    const { views, currentView, hasUnsavedChanges, viewsLoading, canEditCurrentView } = useValues(tableViewLogic)
    const { applyView, updateView, setShowDeleteConfirm, setIsCreating } = useActions(tableViewLogic)

    return (
        <div className="flex flex-wrap items-center gap-2">
            {views.length > 0 ? (
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={
                            <Button variant="outline">
                                {currentView ? (
                                    <ViewVisibilityIcon private={currentView.visibility === 'private'} />
                                ) : null}
                                {currentView?.name ?? 'Select view'}
                                <IconChevronDown />
                            </Button>
                        }
                    />
                    <DropdownMenuContent align="start">
                        <DropdownMenuRadioGroup
                            value={currentView?.id ?? null}
                            onValueChange={(id) => {
                                const view = views.find((candidate) => candidate.id === id)
                                if (view) {
                                    applyView(view)
                                }
                            }}
                        >
                            {views.map((view) => (
                                <DropdownMenuRadioItem key={view.id} value={view.id}>
                                    <span className="min-w-0 flex-1 truncate">{view.name}</span>
                                    <ViewVisibilityIcon private={view.visibility === 'private'} />
                                </DropdownMenuRadioItem>
                            ))}
                        </DropdownMenuRadioGroup>
                        <DropdownMenuSeparator />
                        <DropdownMenuGroup>
                            <DropdownMenuItem onClick={() => setIsCreating(true)}>
                                <IconPlus />
                                Create new view…
                            </DropdownMenuItem>
                            {currentView && canEditCurrentView ? (
                                <>
                                    <DropdownMenuItem onClick={() => promptToRenameView(currentView, updateView)}>
                                        <IconPencil />
                                        Rename "{currentView.name}"…
                                    </DropdownMenuItem>
                                    <DropdownMenuItem
                                        variant="destructive"
                                        onClick={() => setShowDeleteConfirm(currentView.id)}
                                    >
                                        <IconTrash />
                                        Delete "{currentView.name}"
                                    </DropdownMenuItem>
                                </>
                            ) : null}
                        </DropdownMenuGroup>
                    </DropdownMenuContent>
                </DropdownMenu>
            ) : (
                <Button variant="outline" onClick={() => setIsCreating(true)}>
                    <IconDownload />
                    Save current view
                </Button>
            )}

            {currentView && hasUnsavedChanges ? (
                <Button
                    variant="outline"
                    tooltip="Update current view with changes"
                    disabledReason={!canEditCurrentView ? 'You can only edit views you created' : undefined}
                    loading={viewsLoading}
                    // An empty object updates the view with the current state.
                    onClick={() => updateView(currentView.id, {})}
                >
                    <IconDownload />
                    Update "{currentView.name}"
                </Button>
            ) : null}
        </div>
    )
}

function ViewVisibilityIcon({ private: isPrivate }: { private: boolean }): JSX.Element {
    const Icon = isPrivate ? IconUser : IconGlobe
    return (
        <>
            <Icon aria-hidden />
            <span className="sr-only">
                {isPrivate ? 'Only you can see this view.' : 'Everyone on your team can see this view.'}
            </span>
        </>
    )
}
