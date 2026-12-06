import { useActions } from 'kea'
import { memo } from 'react'

import { IconArrowRight, IconChevronDown, IconFilter, IconFolder, IconPerson, IconSparkles } from '@posthog/icons'
import { Button, Skeleton, cn } from '@posthog/quill'

import { getIconForItem, getItemTypeDisplayName } from 'lib/components/Search/searchItemDisplay'
import { capitalizeFirstLetter } from 'lib/utils/strings'

import { ProductIconWrapper, iconForType } from '~/layout/panel-layout/ProjectTree/defaultTree'
import { TODAY_PANES } from '~/layout/today/todayRailItems'
import type { TodayRailPane } from '~/layout/today/todayShellLogic'
import { FileSystemIconType } from '~/queries/schema/schema-general'

import { commandKSearchLogic } from './commandKSearchLogic'
import { CommandKSearchRankedItem } from './CommandKSearchRankedItem'
import { CommandKSearchTime } from './CommandKSearchTime'
import { CommandKRow } from './commandKSections'

export const rowDomId = (key: string): string => `command-k-row-${key.replace(/[^a-zA-Z0-9_-]/g, '_')}`

const SECTIONS_WITH_TYPE_LABEL = new Set(['recents', 'starred', 'results', 'groups'])

function RowBucket({ pane }: { pane: TodayRailPane }): JSX.Element {
    const { icon, label } = TODAY_PANES[pane]
    return (
        <span
            className="ml-auto flex shrink-0 items-center gap-1 pl-2 text-xs text-muted-foreground"
            data-attr="command-k-row-bucket"
        >
            <span className="flex size-3 items-center [&_svg]:size-3" aria-hidden>
                {icon}
            </span>
            <span className="sr-only">in </span>
            {label}
        </span>
    )
}

function RowContent({ row }: { row: CommandKRow }): JSX.Element | null {
    switch (row.kind) {
        case 'filter-key':
            return (
                <>
                    <IconFilter className="size-4 shrink-0 text-muted-foreground" />
                    <span className="shrink-0 font-semibold">
                        {row.negated ? '-' : ''}
                        {row.filter.key}:
                    </span>
                    <span className="truncate text-muted-foreground">{row.filter.description}</span>
                </>
            )
        case 'filter-value': {
            const icon =
                row.filter.key === 'is' && row.option.iconType ? (
                    <ProductIconWrapper type={row.option.iconType}>
                        {iconForType(row.option.iconType as FileSystemIconType)}
                    </ProductIconWrapper>
                ) : row.filter.key === 'createdBy' ? (
                    <IconPerson className="size-4 shrink-0 text-muted-foreground" />
                ) : row.filter.key === 'in' ? (
                    <IconFolder className="size-4 shrink-0 text-muted-foreground" />
                ) : (
                    <IconFilter className="size-4 shrink-0 text-muted-foreground" />
                )
            return (
                <>
                    {icon}
                    <span className="truncate">
                        {row.filter.key === 'name' ? `Name contains "${row.option.label}"` : row.option.label}
                    </span>
                    {row.filter.key === 'createdBy' && row.option.value !== 'me' && (
                        <span className="truncate text-xs text-muted-foreground">{row.option.value}</span>
                    )}
                </>
            )
        }
        case 'ask-ai':
            return (
                <>
                    <IconSparkles className="size-4 shrink-0 text-primary" />
                    <span className="shrink-0">Ask PostHog AI:</span>
                    <span className="truncate text-muted-foreground">{row.question}</span>
                </>
            )
        case 'item': {
            const { item } = row
            if (row.ranked) {
                return (
                    <>
                        <CommandKSearchRankedItem row={row} />
                        {row.bucket && <RowBucket pane={row.bucket} />}
                    </>
                )
            }
            const typeLabel = SECTIONS_WITH_TYPE_LABEL.has(row.section)
                ? item.groupNoun || getItemTypeDisplayName(item.itemType)
                : null
            return (
                <>
                    {getIconForItem(item)}
                    {item.leadingLabel && (
                        <span className="shrink-0 text-xs text-muted-foreground tabular-nums">{item.leadingLabel}</span>
                    )}
                    <span className="truncate">{String(item.displayName || item.name)}</span>
                    {typeLabel && (
                        <span className="shrink-0 text-xs text-muted-foreground">
                            {capitalizeFirstLetter(typeLabel)}
                        </span>
                    )}
                    {item.parentName && (
                        <span className="shrink-0 text-xs text-muted-foreground">in {item.parentName}</span>
                    )}
                    {/* The rail pane replaces the manifest's category, since the rail is how people find products now. */}
                    {row.bucket ? (
                        <RowBucket pane={row.bucket} />
                    ) : (
                        item.productCategory && (
                            <span className="shrink-0 text-xs text-muted-foreground">{item.productCategory}</span>
                        )
                    )}
                    {item.keybinding && <span className="ml-auto shrink-0">{item.keybinding}</span>}
                    {item.lastViewedAt && (
                        <span className="ml-auto shrink-0 text-xs text-muted-foreground">
                            <CommandKSearchTime time={item.lastViewedAt} tooltipLabel="Last used" />
                        </span>
                    )}
                </>
            )
        }
        case 'scope':
            return (
                <>
                    <IconArrowRight className="size-4 shrink-0 text-muted-foreground" />
                    <span className="truncate text-muted-foreground">{row.label}</span>
                </>
            )
        case 'expand':
            return (
                <>
                    <IconChevronDown className="size-4 shrink-0 text-muted-foreground" />
                    <span className="truncate text-muted-foreground">{row.label}</span>
                </>
            )
        default:
            return null
    }
}

interface CommandKSearchRowProps {
    row: CommandKRow
    highlighted: boolean
}

/** What a row shows, beyond its key. Row objects are rebuilt on every keystroke, but this rarely changes. */
const rowContent = (row: CommandKRow): unknown => {
    switch (row.kind) {
        case 'item':
            return row.item
        case 'filter-value':
            return row.option
        case 'filter-key':
            return row.filter
        case 'ask-ai':
            return row.question
        case 'scope':
        case 'expand':
            return row.label
        case 'notice':
            return row.key
        case 'message':
            return row.text
        case 'skeleton':
        case 'loading-more':
            return null
    }
}

const rowDisplay = (row: CommandKRow): string | null =>
    row.kind === 'item'
        ? [row.highlightWords?.join(' '), row.duplicates, row.showType, row.showCreator, row.bucket].join('|')
        : null

export const CommandKSearchRow = memo(
    CommandKSearchRowInner,
    (prev: CommandKSearchRowProps, next: CommandKSearchRowProps) =>
        prev.highlighted === next.highlighted &&
        prev.row.key === next.row.key &&
        rowContent(prev.row) === rowContent(next.row) &&
        rowDisplay(prev.row) === rowDisplay(next.row)
)

function CommandKSearchRowInner({ row, highlighted }: CommandKSearchRowProps): JSX.Element {
    const { activateRow, setHighlightedKey } = useActions(commandKSearchLogic)

    if (row.kind === 'skeleton') {
        return (
            <div className="flex h-8 items-center px-1" role="presentation">
                <Skeleton className="h-5 w-full" />
            </div>
        )
    }

    if (row.kind === 'message') {
        return (
            <div className="flex h-8 items-center px-2 text-sm text-muted-foreground" role="presentation">
                <span className="truncate">{row.text}</span>
            </div>
        )
    }

    const disabledReason = row.kind === 'item' ? row.item.disabledReason : undefined

    return (
        <Button
            id={rowDomId(row.key)}
            role="option"
            aria-selected={highlighted}
            aria-disabled={disabledReason ? true : undefined}
            title={disabledReason}
            tabIndex={-1}
            size="row"
            left
            data-attr={`command-k-row-${row.kind}`}
            className={cn(
                'h-8 w-full min-w-0 gap-1.5 [&>*]:min-w-0',
                highlighted && 'bg-fill-selected',
                disabledReason && 'opacity-50 cursor-not-allowed'
            )}
            // Keep focus in the input so typing continues after a click.
            onMouseDown={(event: React.MouseEvent<HTMLButtonElement>) => event.preventDefault()}
            onMouseMove={() => !highlighted && setHighlightedKey(row.key)}
            onClick={(event: React.MouseEvent<HTMLButtonElement>) =>
                activateRow(row, event.metaKey || event.ctrlKey, 'click')
            }
        >
            <span className="flex w-full min-w-0 items-center gap-1.5">
                <RowContent row={row} />
            </span>
        </Button>
    )
}
