import { useActions, useValues } from 'kea'

import { IconChevronDown, IconNotebook, IconPlus, IconSearch } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuGroup,
    DropdownMenuItem,
    DropdownMenuLabel,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuSeparator,
    DropdownMenuTrigger,
    InputGroup,
    InputGroupAddon,
    InputGroupInput,
    Tooltip,
    TooltipContent,
    TooltipTrigger,
} from '@posthog/quill'

import { AccessControlAction } from 'lib/components/AccessControlAction'

import { SCRATCHPAD_NOTEBOOK, notebooksModel } from '~/models/notebooksModel'
import { AccessControlLevel, AccessControlResourceType } from '~/types'

import { notebookLogic } from '../Notebook/notebookLogic'
import { keepTypingInField } from '../NotebookSelectButton/keepTypingInField'
import { NOTEBOOK_DROPDOWN_LIMIT, notebookSelectButtonLogic } from '../NotebookSelectButton/notebookSelectButtonLogic'
import { QuillNotebookFilterMenu } from '../NotebookSelectButton/QuillNotebookFilterMenu'
import { QuillNotebookMenuNote } from '../NotebookSelectButton/QuillNotebookMenuNote'
import { NotebookTarget } from '../types'
import { notebookPanelLogic } from './notebookPanelLogic'

export function QuillNotebookPanelSwitcher(): JSX.Element {
    const { selectedNotebook } = useValues(notebookPanelLogic)
    const { selectNotebook } = useActions(notebookPanelLogic)
    const { notebook } = useValues(notebookLogic({ shortId: selectedNotebook, target: NotebookTarget.Popover }))
    const logic = notebookSelectButtonLogic({})
    const { showPopover, notebooksLoading, allNotebooks, searchQuery, createdBy } = useValues(logic)
    const { setShowPopover, setSearchQuery, setCreatedBy, loadAllNotebooks } = useActions(logic)
    const { createNotebook } = useActions(notebooksModel)

    const title =
        selectedNotebook === SCRATCHPAD_NOTEBOOK.short_id
            ? 'My scratchpad'
            : notebook
              ? notebook.title || 'Untitled notebook'
              : 'Notebook'
    // The open notebook leads the list, so the radio shows which one is open even when a search would hide it.
    const notebooks = allNotebooks.filter((item) => item.short_id !== selectedNotebook)

    return (
        <DropdownMenu
            // The filter menu opens its own popup outside this menu, which a modal menu would block.
            modal={false}
            open={!!showPopover}
            onOpenChange={(open) => {
                setShowPopover(open)
                if (open) {
                    loadAllNotebooks()
                }
            }}
        >
            <Tooltip>
                <TooltipTrigger
                    render={
                        <DropdownMenuTrigger
                            render={
                                <Button
                                    className="min-w-0 shrink gap-1.5 px-1.5 font-semibold"
                                    data-attr="notebook-panel-switcher"
                                />
                            }
                        />
                    }
                >
                    <span className="min-w-0 truncate ph-no-capture">{title}</span>
                    <IconChevronDown className="size-3 shrink-0 text-muted-foreground" />
                </TooltipTrigger>
                <TooltipContent side="bottom" align="start" className="max-w-80">
                    Switch notebook
                </TooltipContent>
            </Tooltip>
            <DropdownMenuContent align="start" className="w-80">
                <div className="flex items-center gap-1 p-1">
                    <InputGroup size="sm" className="flex-1">
                        <InputGroupAddon align="inline-start">
                            <IconSearch />
                        </InputGroupAddon>
                        <InputGroupInput
                            placeholder="Search notebooks"
                            aria-label="Search notebooks"
                            value={searchQuery}
                            onChange={(event) => setSearchQuery(event.target.value)}
                            onKeyDown={keepTypingInField}
                            autoFocus
                        />
                    </InputGroup>
                    <QuillNotebookFilterMenu createdBy={createdBy} setCreatedBy={setCreatedBy} />
                </div>
                <DropdownMenuGroup>
                    <AccessControlAction
                        resourceType={AccessControlResourceType.Notebook}
                        minAccessLevel={AccessControlLevel.Editor}
                    >
                        <DropdownMenuItem
                            onClick={() => createNotebook(NotebookTarget.Popover)}
                            data-attr="notebook-panel-switcher-create"
                        >
                            <IconPlus />
                            New notebook
                        </DropdownMenuItem>
                    </AccessControlAction>
                </DropdownMenuGroup>
                <DropdownMenuSeparator />
                <DropdownMenuRadioGroup value={selectedNotebook} onValueChange={(value) => selectNotebook(value)}>
                    <DropdownMenuLabel>Notebooks</DropdownMenuLabel>
                    <DropdownMenuRadioItem value={selectedNotebook} className="ph-no-capture">
                        <span className="truncate">{title}</span>
                    </DropdownMenuRadioItem>
                    {selectedNotebook !== SCRATCHPAD_NOTEBOOK.short_id && (
                        <DropdownMenuRadioItem value={SCRATCHPAD_NOTEBOOK.short_id}>
                            <IconNotebook />
                            My scratchpad
                        </DropdownMenuRadioItem>
                    )}
                    {notebooksLoading && !notebooks.length ? (
                        <QuillNotebookMenuNote>Loading…</QuillNotebookMenuNote>
                    ) : notebooks.length ? (
                        notebooks.map((item) => (
                            <DropdownMenuRadioItem key={item.short_id} value={item.short_id} className="ph-no-capture">
                                <span className="truncate">{item.title || `Untitled (${item.short_id})`}</span>
                            </DropdownMenuRadioItem>
                        ))
                    ) : searchQuery ? (
                        <QuillNotebookMenuNote>No matching notebooks</QuillNotebookMenuNote>
                    ) : null}
                </DropdownMenuRadioGroup>
                {allNotebooks.length >= NOTEBOOK_DROPDOWN_LIMIT && (
                    <QuillNotebookMenuNote>
                        Showing the first {NOTEBOOK_DROPDOWN_LIMIT}. Search to find others.
                    </QuillNotebookMenuNote>
                )}
            </DropdownMenuContent>
        </DropdownMenu>
    )
}
