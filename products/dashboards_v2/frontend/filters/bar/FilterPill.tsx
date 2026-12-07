import './FilterPill.css'

import { useRef, useState } from 'react'

import { IconLock } from '@posthog/icons'
import {
    Button,
    ButtonGroup,
    ContextMenu,
    ContextMenuContent,
    ContextMenuGroup,
    ContextMenuItem,
    ContextMenuSeparator,
    ContextMenuTrigger,
    Popover,
    PopoverContent,
} from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import { parseOnce } from '../../schema/parseOnce'
import type { FilterAction, FilterDefinition } from '../filterDefinition'
import { findFilterKind } from '../filterSpec'
import { FilterActionMenuItems } from './FilterActionMenuItems'

const CONTEXT_MENU_PARTS = { Group: ContextMenuGroup, Separator: ContextMenuSeparator, Item: ContextMenuItem }

export type FilterPillProps = {
    filter: SavedFilter
    /** The kinds of filter the page supports. A filter of any other kind shows that it can't be used here. */
    kinds: FilterDefinition[]
    value: unknown
    onChange: (value: unknown) => void
    onRemove?: () => void
    /** Moves the filter onto the bar or off it. Left out, the pill offers no pin action. */
    placement?: { pinned: boolean; onChange: (pinned: boolean) => void }
    /** The dashboard's other filters, which an `Editor` checks a change against. */
    others?: SavedFilter[]
    /** Saves new settings for the filter. Shown only for a kind with an `Editor`. */
    onUpdate?: (change: { label?: string; config: unknown }) => void
    /** Whether this person can change a locked filter. Left out, a locked filter shows read-only. */
    canChangeLocked?: boolean
    defaultOpen?: boolean
}

export function FilterPill({
    filter,
    kinds,
    value,
    onChange,
    onRemove,
    placement,
    onUpdate,
    others = [],
    canChangeLocked,
    defaultOpen,
}: FilterPillProps): JSX.Element {
    const [editing, setEditing] = useState(false)
    const pillRef = useRef<HTMLSpanElement>(null)
    const definition = findFilterKind(kinds, filter.type)
    // A dashboard loads with any filter config, so a control only gets one its own type accepts.
    const validConfig = !!definition && parseOnce(definition.configSchema, filter.config).success
    // A dashed outline marks a filter that has no value yet, so it does not narrow the panels. A pinned filter, such as
    // the time range, always shows what applies, so it never looks unset.
    const unset = value === undefined && !definition?.pinned
    const readOnly = !!filter.locked && !canChangeLocked
    const Editor = validConfig && onUpdate ? definition?.Editor : undefined
    const actions: FilterAction[] = []
    if (placement) {
        actions.push({
            key: 'pin',
            label: placement.pinned ? 'Unpin from bar' : 'Pin to bar',
            dataAttr: 'dashboard-v2-pin-filter',
            onSelect: () => placement.onChange(!placement.pinned),
        })
    }
    if (Editor) {
        actions.push({
            key: 'edit',
            label: 'Edit…',
            dataAttr: 'dashboard-v2-edit-filter',
            onSelect: () => setEditing(true),
        })
    }
    if (onRemove) {
        actions.push({
            key: 'remove',
            label: 'Remove',
            dataAttr: 'dashboard-v2-remove-filter',
            onSelect: onRemove,
            destructive: true,
        })
    }
    const group = (
        <ButtonGroup className={unset ? 'FilterPill--unset' : undefined}>
            {definition && validConfig ? (
                // `inert` blocks keyboard as well as mouse, which CSS can't; React 18 types lack the prop.
                <div className="FilterPill__control" {...(readOnly ? ({ inert: '' } as object) : {})}>
                    <definition.Control
                        filter={filter}
                        value={value}
                        onChange={onChange}
                        defaultOpen={defaultOpen}
                        actions={actions}
                    />
                </div>
            ) : (
                <Button
                    size="sm"
                    variant="outline"
                    disabledReason={
                        definition ? "This filter's settings aren't valid" : "This page can't use this kind of filter"
                    }
                >
                    {filter.label ?? filter.type}
                </Button>
            )}
            {readOnly && (
                <Button
                    size="icon-sm"
                    variant="outline"
                    aria-label="Locked"
                    disabledReason="Locked. You can't change this filter"
                >
                    <IconLock />
                </Button>
            )}
            {Editor && onUpdate && (
                <Popover open={editing} onOpenChange={setEditing}>
                    <PopoverContent anchor={pillRef} align="start" className="FilterPill__editor">
                        <Editor
                            filter={filter}
                            others={others}
                            onSave={(change) => {
                                setEditing(false)
                                onUpdate(change)
                            }}
                            onCancel={() => setEditing(false)}
                        />
                    </PopoverContent>
                </Popover>
            )}
        </ButtonGroup>
    )
    if (actions.length === 0 || readOnly) {
        return (
            <span ref={pillRef} className="FilterPill">
                {group}
            </span>
        )
    }
    // Right-click reaches the same actions as the bottom of the filter's own dropdown, without opening it first.
    return (
        <ContextMenu>
            <ContextMenuTrigger render={<span ref={pillRef} className="FilterPill" />}>{group}</ContextMenuTrigger>
            <ContextMenuContent>
                <FilterActionMenuItems actions={actions} parts={CONTEXT_MENU_PARTS} separated={false} />
            </ContextMenuContent>
        </ContextMenu>
    )
}
