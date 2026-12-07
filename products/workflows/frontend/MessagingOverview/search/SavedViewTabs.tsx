import { useActions, useValues } from 'kea'

import { IconChevronDown, IconEllipsis, IconPlus } from '@posthog/icons'
import { LemonButton, LemonDialog, LemonInput, LemonMenu, LemonTabs } from '@posthog/lemon-ui'

import { LemonField } from 'lib/lemon-ui/LemonField'

import type { SavedViewTable } from './facets'
import { SAVED_VIEW_NAME_MAX_LENGTH, SavedView, savableQuery, savedViewsLogic } from './savedViewsLogic'

export interface BuiltInView {
    id: string
    name: string
    count?: number
}

const VISIBLE_SAVED_VIEWS = 4

function openNameDialog(title: string, initialName: string, onSubmit: (name: string) => void): void {
    LemonDialog.openForm({
        title,
        initialValues: { name: initialName },
        content: (
            <LemonField name="name">
                <LemonInput placeholder="Name this view" autoFocus maxLength={SAVED_VIEW_NAME_MAX_LENGTH} />
            </LemonField>
        ),
        errors: {
            name: (name: string) =>
                !name?.trim()
                    ? 'Enter a name'
                    : name.trim().length > SAVED_VIEW_NAME_MAX_LENGTH
                      ? `Use up to ${SAVED_VIEW_NAME_MAX_LENGTH} characters`
                      : undefined,
        },
        onSubmit: ({ name }) => onSubmit(name),
    })
}

export function SavedViewTabs({
    table,
    builtIns,
    activeViewId,
    query,
    onSelect,
}: {
    table: SavedViewTable
    builtIns: BuiltInView[]
    activeViewId: string
    query: string
    /** `query` is set when the selection should also replace the search, such as after deleting the active view. */
    onSelect: (viewId: string, view: SavedView | null, query?: string) => void
}): JSX.Element {
    const logic = savedViewsLogic({ table })
    const { views, canAddView } = useValues(logic)
    const { saveView, renameView, deleteView } = useActions(logic)

    const shown = views.slice(0, VISIBLE_SAVED_VIEWS)
    const overflow = views.slice(VISIBLE_SAVED_VIEWS)
    const activeOverflow = overflow.find((view) => view.id === activeViewId)
    const activeSaved = views.find((view) => view.id === activeViewId)
    const savable = savableQuery(table, query)
    const matchesSaved = views.some((view) => view.query === savable)
    const select = (id: string): void => onSelect(id, views.find((view) => view.id === id) ?? null)

    return (
        <LemonTabs
            size="small"
            activeKey={activeOverflow ? activeOverflow.id : activeViewId}
            onChange={select}
            data-attr={`messaging-hub-${table}-views`}
            tabs={[
                ...builtIns.map((view) => ({
                    key: view.id,
                    label: (
                        <span className="flex items-center gap-1">
                            {view.name}
                            {view.count !== undefined && (
                                <span className="text-xs tabular-nums text-secondary">{view.count}</span>
                            )}
                        </span>
                    ),
                    'data-attr': `messaging-hub-${table}-view-built-in`,
                })),
                ...[...shown, ...(activeOverflow ? [activeOverflow] : [])].map((view) => ({
                    key: view.id,
                    label: <span className="ph-no-capture max-w-40 truncate">{view.name}</span>,
                    'data-attr': `messaging-hub-${table}-view-saved`,
                })),
            ]}
            rightSlot={
                <div className="flex items-center gap-1">
                    {overflow.length > 0 && (
                        <LemonMenu
                            items={overflow.map((view) => ({
                                label: <span className="ph-no-capture">{view.name}</span>,
                                onClick: () => select(view.id),
                            }))}
                        >
                            <LemonButton
                                size="xsmall"
                                sideIcon={<IconChevronDown />}
                                data-attr={`messaging-hub-${table}-views-more`}
                            >
                                More ({overflow.length})
                            </LemonButton>
                        </LemonMenu>
                    )}
                    {activeSaved && (
                        <LemonMenu
                            items={[
                                {
                                    label: 'Rename view',
                                    onClick: () =>
                                        openNameDialog('Rename view', activeSaved.name, (name) =>
                                            renameView(activeSaved.id, name)
                                        ),
                                },
                                {
                                    label: 'Delete view',
                                    status: 'danger',
                                    onClick: () =>
                                        LemonDialog.open({
                                            title: 'Delete this view?',
                                            description:
                                                'The view goes away for you in this project. Your messages stay as they are.',
                                            primaryButton: {
                                                children: 'Delete',
                                                status: 'danger',
                                                onClick: () => {
                                                    deleteView(activeSaved.id)
                                                    onSelect(builtIns[0].id, null, '')
                                                },
                                            },
                                            secondaryButton: { children: 'Cancel' },
                                        }),
                                },
                            ]}
                        >
                            <LemonButton
                                size="xsmall"
                                icon={<IconEllipsis />}
                                aria-label="View options"
                                data-attr={`messaging-hub-${table}-view-options`}
                            />
                        </LemonMenu>
                    )}
                    {savable && !matchesSaved && (
                        <LemonButton
                            size="xsmall"
                            type="secondary"
                            icon={<IconPlus />}
                            disabledReason={canAddView ? undefined : 'Delete a saved view to save another'}
                            onClick={() => openNameDialog('Save view', '', (name) => saveView(name, query))}
                            data-attr={`messaging-hub-${table}-view-save`}
                        >
                            Save view
                        </LemonButton>
                    )}
                </div>
            }
        />
    )
}
