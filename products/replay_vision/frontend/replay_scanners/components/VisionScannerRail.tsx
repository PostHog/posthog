import { useActions, useValues } from 'kea'
import { useMemo } from 'react'

import { IconChevronRight, IconFilter, IconGraph, IconSearch } from '@posthog/icons'
import { LemonButton, LemonDivider, LemonMenu, LemonMenuItem, LemonSkeleton } from '@posthog/lemon-ui'

import { cn } from 'lib/utils/css-classes'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'
import { userLogic } from 'scenes/userLogic'

import { visionScannersListLogic } from '../../logics/visionScannersListLogic'
import { highlightFeedLogic } from '../highlightFeedLogic'
import {
    SCANNER_RAIL_LIMIT,
    type ScannerRailEntry,
    type ScannerRailSort,
    arrangeScannerRail,
    knownRailSort,
    scannerName,
    scannerRailEntries,
} from '../scannerRail'
import { scannerRailLogic } from '../scannerRailLogic'
import { AllScannersPanel } from './AllScannersPanel'
import { CreateScannerButton } from './CreateScannerButton'
import { ScannerStatusLabel } from './ScannerStatusLabel'

function RailRowDetail({ entry }: { entry: ScannerRailEntry }): JSX.Element {
    return (
        <span className="flex items-center gap-2">
            <ScannerStatusLabel status={entry.status} />
            {entry.highlightCount ? (
                <span className="text-secondary">· {pluralize(entry.highlightCount, 'highlight')}</span>
            ) : null}
        </span>
    )
}

function RailFilterMenu({
    onlyMine,
    onOnlyMineChange,
    sort,
    onSortChange,
}: {
    onlyMine: boolean
    onOnlyMineChange: ((onlyMine: boolean) => void) | null
    sort: ScannerRailSort
    onSortChange: (sort: ScannerRailSort) => void
}): JSX.Element {
    const sortItem = (value: ScannerRailSort, label: string): LemonMenuItem => ({
        label,
        active: sort === value,
        onClick: () => onSortChange(value),
    })
    return (
        <LemonMenu
            items={[
                onOnlyMineChange && {
                    title: 'Show',
                    items: [
                        { label: 'All scanners', active: !onlyMine, onClick: () => onOnlyMineChange(false) },
                        { label: 'Only my scanners', active: onlyMine, onClick: () => onOnlyMineChange(true) },
                    ],
                },
                {
                    title: 'Sort by',
                    items: [
                        sortItem('newest', 'Newest first'),
                        sortItem('oldest', 'Oldest first'),
                        sortItem('observations', 'Most observations'),
                        sortItem('name', 'Name'),
                    ],
                },
            ]}
            placement="bottom-end"
        >
            <LemonButton
                size="xsmall"
                icon={<IconFilter />}
                active={onlyMine}
                tooltip={onlyMine ? undefined : onOnlyMineChange ? 'Filter and sort scanners' : 'Sort scanners'}
                data-attr="vision-home-rail-filter"
            >
                {onlyMine ? 'Mine' : undefined}
            </LemonButton>
        </LemonMenu>
    )
}

const RAIL_GRID = 'grid grid-cols-1 gap-2 sm:grid-cols-2 md:grid-cols-3 lg:grid-cols-1'

/** The heading and the list are separate grid items, so the home can line each up with its feed counterpart. */
export function VisionScannerRail({
    headingClassName,
    listClassName,
}: {
    headingClassName?: string
    listClassName?: string
}): JSX.Element {
    const { scanners, scannersLoading } = useValues(visionScannersListLogic)
    const { highlightCountsByScanner } = useValues(highlightFeedLogic)

    const entries = useMemo(
        () => scannerRailEntries(scanners, highlightCountsByScanner),
        [scanners, highlightCountsByScanner]
    )

    const { user } = useValues(userLogic)
    const { onlyMine: wantsOnlyMine, sort: storedSort } = useValues(scannerRailLogic)
    const sort = knownRailSort(storedSort)
    const { setOnlyMine, setSort } = useActions(scannerRailLogic)
    const mineCount = entries.filter((entry) => entry.scanner.created_by?.uuid === user?.uuid).length
    // "Only mine" means something only when the viewer made some of the scanners but not all of them.
    const canFilterMine = mineCount > 0 && mineCount < entries.length
    const onlyMine = wantsOnlyMine && canFilterMine
    const arranged = arrangeScannerRail(entries, { onlyCreatedBy: onlyMine ? (user?.uuid ?? null) : null, sort })
    const showsFilter = canFilterMine || sort !== 'newest' || entries.length > SCANNER_RAIL_LIMIT

    const shown = arranged.slice(0, SCANNER_RAIL_LIMIT)
    const overflow = arranged.slice(SCANNER_RAIL_LIMIT)

    return (
        <>
            <div className={cn('flex items-center justify-between gap-2', headingClassName)}>
                <h3 className="m-0 text-base font-semibold">Scanners</h3>
                {showsFilter && (
                    <RailFilterMenu
                        onlyMine={onlyMine}
                        onOnlyMineChange={canFilterMine ? setOnlyMine : null}
                        sort={sort}
                        onSortChange={setSort}
                    />
                )}
            </div>
            <nav className={listClassName} aria-label="Scanners">
                {scanners.length === 0 && scannersLoading ? (
                    <div className={RAIL_GRID}>
                        <LemonSkeleton className="h-14 rounded-lg" repeat={3} />
                    </div>
                ) : (
                    <ul className={RAIL_GRID}>
                        {shown.map((entry) => (
                            <li key={entry.scanner.id} className="rounded-lg border bg-surface-primary p-1">
                                <LemonButton
                                    fullWidth
                                    size="small"
                                    to={urls.replayVision(entry.scanner.id)}
                                    sideIcon={<IconChevronRight />}
                                    data-attr="vision-home-rail-scanner"
                                >
                                    <span className="flex min-w-0 flex-col items-start">
                                        <span className="w-full truncate font-semibold">
                                            {scannerName(entry.scanner)}
                                        </span>
                                        <span className="text-xs font-normal text-secondary">
                                            <RailRowDetail entry={entry} />
                                        </span>
                                    </span>
                                </LemonButton>
                            </li>
                        ))}
                        {overflow.length > 0 && (
                            <li className="rounded-lg border bg-surface-primary p-1">
                                <AllScannersPanel entries={arranged} onlyMine={onlyMine} />
                            </li>
                        )}
                        {/* Past the limit the header's New scanner is enough, and the rail stays a list of scanners. */}
                        {overflow.length === 0 && (
                            <li>
                                <CreateScannerButton
                                    acceptedLabel="New scanner"
                                    dataAttr="vision-home-rail-new-scanner"
                                    fullWidth
                                />
                            </li>
                        )}
                    </ul>
                )}
                <LemonDivider className="my-2" />
                <div className="flex flex-col">
                    <LemonButton
                        fullWidth
                        size="small"
                        icon={<IconSearch />}
                        to={urls.replayVisionSearch()}
                        data-attr="vision-home-rail-search"
                    >
                        Search observations
                    </LemonButton>
                    <LemonButton
                        fullWidth
                        size="small"
                        icon={<IconGraph />}
                        to={urls.replayVisionUsage()}
                        data-attr="vision-home-rail-usage"
                    >
                        Usage
                    </LemonButton>
                </div>
            </nav>
        </>
    )
}
