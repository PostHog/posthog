import clsx from 'clsx'
import { useId, useState } from 'react'

import { IconChevronRight, IconLock, IconWarning } from '@posthog/icons'
import { LemonTag, Tooltip } from '@posthog/lemon-ui'

import { type ScopePickerGroup, type ScopePickerRow, type ScopeAccessLevel, countScopeRowsByLevel } from 'lib/scopes'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'

import { QuillScopeAccessGroup } from './QuillScopeAccessGroup'
import { ScopeAccessRow } from './ScopeAccessRow'
import { ScopeRowsLevelControl } from './ScopeRowsLevelControl'

interface ScopeAccessGroupProps {
    group: ScopePickerGroup
    onChangeRow: (scopeObject: string, level: ScopeAccessLevel) => void
    onChangeGroup: (scopeObjects: string[], level: ScopeAccessLevel) => void
    /** Whether the rows show on first render. */
    defaultOpen?: boolean
    /** Prefix of the `data-attr`s: `<prefix>-toggle-<slug>` on the toggle, `<prefix>-<slug>-<level>` on an option. */
    dataAttrPrefix: string
}

function HiddenRowMarkers({ rows }: { rows: ScopePickerRow[] }): JSX.Element {
    return (
        <>
            {rows.some((row) => row.disabledReasons.none) && (
                <Tooltip title="Some of these permissions can't be removed" openOnClick>
                    <IconLock className="shrink-0 text-muted" />
                </Tooltip>
            )}
            {rows.some((row) => row.warning) && (
                <Tooltip title="Some of these permissions have a warning" openOnClick>
                    <IconWarning className="shrink-0 text-warning" />
                </Tooltip>
            )}
        </>
    )
}

/** A collapsible group of scope rows with a control that sets every row at once. */
export function ScopeAccessGroup({
    group,
    onChangeRow,
    onChangeGroup,
    defaultOpen = false,
    dataAttrPrefix,
}: ScopeAccessGroupProps): JSX.Element {
    const { label, rows } = group
    const [open, setOpen] = useState(defaultOpen)
    const panelId = useId()
    const counts = countScopeRowsByLevel(rows)
    const groupSlug = label.toLowerCase().replace(/[^a-z0-9]+/g, '-')
    const quillSurface = useQuillSurface()

    if (quillSurface) {
        return (
            <QuillScopeAccessGroup
                group={group}
                open={open}
                onOpenChange={setOpen}
                counts={counts}
                groupSlug={groupSlug}
                onChangeRow={onChangeRow}
                onChangeGroup={onChangeGroup}
                dataAttrPrefix={dataAttrPrefix}
            />
        )
    }

    return (
        <div className="border-t border-border first:border-t-0 @container/scope-group">
            {/* The header stays on one line. In a narrow container, such as an OAuth popup window,
                the label truncates and the counts hide, so the control keeps its place. */}
            <div className="flex items-center gap-2 py-2 min-h-10">
                <button
                    type="button"
                    className="flex items-center gap-2 flex-1 min-w-0 text-left font-semibold cursor-pointer bg-transparent border-0 p-0 text-inherit"
                    onClick={() => setOpen(!open)}
                    aria-expanded={open}
                    aria-controls={panelId}
                    data-attr={`${dataAttrPrefix}-toggle-${groupSlug}`}
                >
                    <IconChevronRight
                        className={clsx(
                            'shrink-0 text-muted transition-transform motion-reduce:transition-none',
                            open && 'rotate-90'
                        )}
                    />
                    <span className="truncate">{label}</span>
                </button>
                {/* A closed group hides its rows, so it shows that some of them are locked or carry a warning. */}
                {!open && <HiddenRowMarkers rows={rows} />}
                <div className="flex items-center gap-2 ml-auto shrink-0">
                    <span className="hidden @min-[36rem]/scope-group:flex items-center gap-2">
                        <span className="text-xs text-muted whitespace-nowrap">
                            <span translate="no">{rows.length}</span> {rows.length === 1 ? 'permission' : 'permissions'}
                        </span>
                        <span className="flex items-center gap-1">
                            {counts.none > 0 && (
                                <LemonTag size="small" type="muted">
                                    <span translate="no">{counts.none}</span> none
                                </LemonTag>
                            )}
                            {counts.read > 0 && (
                                <LemonTag size="small" type="success">
                                    <span translate="no">{counts.read}</span> read
                                </LemonTag>
                            )}
                            {counts.write > 0 && (
                                <LemonTag size="small" type="warning">
                                    <span translate="no">{counts.write}</span> write
                                </LemonTag>
                            )}
                        </span>
                    </span>
                    {!open && (
                        <ScopeRowsLevelControl
                            rows={rows}
                            onChange={onChangeGroup}
                            ariaLabel={`${label} access`}
                            dataAttrPrefix={`${dataAttrPrefix}-${groupSlug}`}
                        />
                    )}
                </div>
            </div>
            {open && (
                <div id={panelId} className="flex flex-col pb-2 pl-7">
                    {rows.map((row) => (
                        <ScopeAccessRow key={row.key} row={row} onChange={onChangeRow} />
                    ))}
                </div>
            )}
        </div>
    )
}
