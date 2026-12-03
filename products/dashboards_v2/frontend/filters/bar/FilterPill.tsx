import './FilterPill.css'

import { IconLock, IconUnlock, IconX } from '@posthog/icons'
import { Button, ButtonGroup } from '@posthog/quill'

import type { SavedFilter } from '../../dashboard/document/dashboardTypes'
import { parseOnce } from '../../schema/parseOnce'
import type { FilterDefinition } from '../filterDefinition'
import { findFilterKind } from '../filterSpec'

export type FilterPillProps = {
    filter: SavedFilter
    /** The kinds of filter the page supports. A filter of any other kind shows that it can't be used here. */
    kinds: FilterDefinition[]
    value: unknown
    onChange: (value: unknown) => void
    onRemove?: () => void
    /** Locks the filter to a value for viewers, or unlocks it with none. Left out, a locked filter shows read-only. */
    onLockedChange?: (value: unknown) => void
    defaultOpen?: boolean
}

export function FilterPill({
    filter,
    kinds,
    value,
    onChange,
    onRemove,
    onLockedChange,
    defaultOpen,
}: FilterPillProps): JSX.Element {
    const definition = findFilterKind(kinds, filter.type)
    // A dashboard loads with any filter config, so a control only gets one its own type accepts.
    const validConfig = !!definition && parseOnce(definition.configSchema, filter.config).success
    // A dashed outline marks a filter that has no value yet, so it does not narrow the panels. A pinned filter, such as
    // the time range, always shows what applies, so it never looks unset.
    const unset = value === undefined && !definition?.pinned
    const readOnly = !!filter.locked && !onLockedChange
    // React 18 types have no `inert` prop, and it takes the empty string to turn the attribute on.
    const inertProps = readOnly ? ({ inert: '' } as object) : {}
    return (
        <ButtonGroup className={unset ? 'FilterPill--unset' : undefined}>
            {definition && validConfig ? (
                <div className="FilterPill__control" {...inertProps}>
                    <definition.Control filter={filter} value={value} onChange={onChange} defaultOpen={defaultOpen} />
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
                    disabledReason="An editor locked this filter"
                >
                    <IconLock />
                </Button>
            )}
            {onLockedChange && (
                <Button
                    size="icon-sm"
                    variant="outline"
                    aria-label={filter.locked ? 'Unlock for viewers' : 'Lock for viewers'}
                    tooltip={filter.locked ? 'Unlock for viewers' : 'Lock to this value for viewers'}
                    disabledReason={!filter.locked && value === undefined ? 'Pick a value to lock' : undefined}
                    data-attr="dashboard-v2-lock-filter"
                    onClick={() => onLockedChange(filter.locked ? undefined : value)}
                >
                    {filter.locked ? <IconLock /> : <IconUnlock />}
                </Button>
            )}
            {onRemove && (
                <Button
                    size="icon-sm"
                    variant="outline"
                    aria-label="Remove filter"
                    tooltip="Remove filter"
                    data-attr="dashboard-v2-remove-filter"
                    onClick={onRemove}
                >
                    <IconX />
                </Button>
            )}
        </ButtonGroup>
    )
}
