import { useValues } from 'kea'
import { useMemo, useState } from 'react'

import { IconChevronDown, IconChevronRight, IconGraph, IconSearch } from '@posthog/icons'
import { LemonButton, LemonDivider, LemonInput, LemonMenu, LemonMenuItem, LemonSkeleton } from '@posthog/lemon-ui'

import { cn } from 'lib/utils/css-classes'
import { pluralize } from 'lib/utils/strings'
import { urls } from 'scenes/urls'

import { visionScannersListLogic } from '../../logics/visionScannersListLogic'
import { highlightFeedLogic } from '../highlightFeedLogic'
import { SCANNER_RAIL_LIMIT, type ScannerRailEntry, scannerRailEntries } from '../scannerRail'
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

const MENU_SEARCH_THRESHOLD = 15

function MoreScannersMenu({ entries }: { entries: ScannerRailEntry[] }): JSX.Element {
    const [search, setSearch] = useState('')
    const query = search.trim().toLowerCase()
    const matches = query
        ? entries.filter((entry) => (entry.scanner.name || 'Untitled scanner').toLowerCase().includes(query))
        : entries
    const searchItem: LemonMenuItem = {
        custom: true,
        label: (
            <LemonInput
                type="search"
                size="small"
                autoFocus
                placeholder="Search scanners"
                value={search}
                onChange={setSearch}
                // The menu reads arrow and letter keys for its own navigation; typing belongs to the field.
                onKeyDown={(event) => event.stopPropagation()}
                className="m-1"
                data-attr="vision-home-rail-more-scanners-search"
            />
        ),
    }
    const scannerItems: LemonMenuItem[] = matches.map((entry) => ({
        label: entry.scanner.name || 'Untitled scanner',
        to: urls.replayVision(entry.scanner.id),
    }))
    return (
        <LemonMenu
            items={[
                ...(entries.length > MENU_SEARCH_THRESHOLD ? [searchItem] : []),
                ...(scannerItems.length > 0
                    ? scannerItems
                    : [{ label: 'No scanners match', disabledReason: 'Try another name' }]),
            ]}
            placement="bottom-start"
            onVisibilityChange={(visible) => !visible && setSearch('')}
        >
            <LemonButton
                fullWidth
                size="small"
                className="min-h-12"
                sideIcon={<IconChevronDown />}
                data-attr="vision-home-rail-more-scanners"
            >
                <span className="font-semibold">{pluralize(entries.length, 'more scanner', 'more scanners')}</span>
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
}): JSX.Element | null {
    const { scanners, scannersLoading } = useValues(visionScannersListLogic)
    const { highlightCountsByScanner } = useValues(highlightFeedLogic)

    const entries = useMemo(
        () => scannerRailEntries(scanners, highlightCountsByScanner),
        [scanners, highlightCountsByScanner]
    )

    if (scanners.length === 0 && !scannersLoading) {
        return null
    }
    const shown = entries.slice(0, SCANNER_RAIL_LIMIT)
    const overflow = entries.slice(SCANNER_RAIL_LIMIT)

    return (
        <>
            <h3 className={cn('m-0 text-base font-semibold', headingClassName)}>Scanners</h3>
            <nav className={listClassName} aria-label="Scanners">
                {scanners.length === 0 ? (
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
                                            {entry.scanner.name || 'Untitled scanner'}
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
                                <MoreScannersMenu entries={overflow} />
                            </li>
                        )}
                        <li className="rounded-lg border border-dashed border-accent bg-accent-highlight-secondary p-1">
                            <CreateScannerButton
                                acceptedLabel="New scanner"
                                dataAttr="vision-scanner-create"
                                type="tertiary"
                                fullWidth
                                className="min-h-12 font-semibold text-accent"
                            />
                        </li>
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
