import { useState } from 'react'

import { IconChevronRight } from '@posthog/icons'
import { LemonButton, LemonInput } from '@posthog/lemon-ui'

import { TZLabel } from 'lib/components/TZLabel'
import { Popover } from 'lib/lemon-ui/Popover'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { urls } from 'scenes/urls'

import { type ScannerRailEntry, scannerName } from '../scannerRail'
import { ScannerStatusLabel } from './ScannerStatusLabel'

const COLUMNS =
    'grid w-full items-center gap-3 grid-cols-[minmax(0,1fr)_3.5rem_6.5rem] sm:grid-cols-[minmax(0,1fr)_9rem_3.5rem_6.5rem]'

export function AllScannersPanel({
    entries,
    onlyMine,
}: {
    entries: ScannerRailEntry[]
    onlyMine: boolean
}): JSX.Element {
    const [visible, setVisible] = useState(false)
    const [search, setSearch] = useState('')
    const close = (): void => {
        setVisible(false)
        setSearch('')
    }
    const query = search.trim().toLowerCase()
    const matches = query
        ? entries.filter((entry) => scannerName(entry.scanner).toLowerCase().includes(query))
        : entries

    return (
        <Popover
            visible={visible}
            onClickOutside={close}
            placement="right-end"
            fallbackPlacements={['bottom-start', 'top-start']}
            overlay={
                <div className="flex w-[34rem] max-w-[calc(100vw-2rem)] flex-col gap-2 p-1">
                    <LemonInput
                        type="search"
                        size="small"
                        autoFocus
                        fullWidth
                        placeholder="Search scanners"
                        value={search}
                        onChange={setSearch}
                        data-attr="vision-home-all-scanners-search"
                    />
                    <div className="flex max-h-[min(28rem,60vh)] flex-col overflow-y-auto">
                        <div
                            className={`${COLUMNS} sticky top-0 z-10 border-b bg-surface-primary px-2 pb-1 text-xs font-semibold text-secondary`}
                        >
                            <span>Name</span>
                            <span className="hidden sm:block">Status</span>
                            <span className="text-center">Creator</span>
                            <span className="text-right">Created</span>
                        </div>
                        {matches.length === 0 ? (
                            <div className="px-2 py-4 text-center text-secondary">No scanners match</div>
                        ) : (
                            matches.map((entry) => (
                                <LemonButton
                                    key={entry.scanner.id}
                                    size="small"
                                    fullWidth
                                    to={urls.replayVision(entry.scanner.id)}
                                    onClick={close}
                                    data-attr="vision-home-all-scanners-row"
                                >
                                    <span className={COLUMNS}>
                                        <span className="truncate">{scannerName(entry.scanner)}</span>
                                        <span className="hidden whitespace-nowrap text-xs font-normal sm:block">
                                            <ScannerStatusLabel status={entry.status} />
                                        </span>
                                        <span className="flex justify-center">
                                            <ProfilePicture
                                                user={entry.scanner.created_by ?? undefined}
                                                size="xs"
                                                title={
                                                    entry.scanner.created_by?.first_name ||
                                                    entry.scanner.created_by?.email
                                                }
                                            />
                                        </span>
                                        <span className="text-right text-xs font-normal text-secondary">
                                            <TZLabel time={entry.scanner.created_at} showPopover={false} />
                                        </span>
                                    </span>
                                </LemonButton>
                            ))
                        )}
                    </div>
                </div>
            }
        >
            <LemonButton
                fullWidth
                size="small"
                className="min-h-10"
                sideIcon={<IconChevronRight />}
                onClick={() => (visible ? close() : setVisible(true))}
                aria-haspopup="dialog"
                aria-expanded={visible}
                active={visible}
                data-attr="vision-home-all-scanners"
            >
                <span className="font-semibold">
                    {onlyMine ? `All ${entries.length} of your scanners` : `All ${entries.length} scanners`}
                </span>
            </LemonButton>
        </Popover>
    )
}
