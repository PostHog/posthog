import { useActions, useMountedLogic, useValues } from 'kea'
import { ReactNode } from 'react'

import { IconSidebarClose } from '@posthog/icons'
import { LemonBadge, LemonButton, LemonSegmentedButton } from '@posthog/lemon-ui'

import { highlightPicksLogic } from '../highlightPicksLogic'
import { highlightPicksStarterLogic } from '../highlightPicksStarterLogic'
import { HighlightPicksList } from './HighlightPicksList'

interface HighlightPicksListColumnProps {
    recordingsList: ReactNode
    onCollapse?: () => void
}

export function HighlightPicksListColumn({ recordingsList, onCollapse }: HighlightPicksListColumnProps): JSX.Element {
    const picksLogic = useMountedLogic(highlightPicksLogic)
    const { effectiveListMode, unwatchedCount } = useValues(picksLogic)
    const { setListMode } = useActions(picksLogic)
    useMountedLogic(highlightPicksStarterLogic(picksLogic.props))

    return (
        <>
            <div className="mb-2 flex items-center gap-1">
                <LemonSegmentedButton
                    size="small"
                    fullWidth
                    className="min-w-0 flex-1"
                    value={effectiveListMode}
                    onChange={setListMode}
                    options={[
                        {
                            value: 'picks',
                            label: (
                                <span className="flex items-center gap-1">
                                    <span>Highlights</span>
                                    {unwatchedCount > 0 && (
                                        <LemonBadge.Number count={unwatchedCount} size="small" status="muted" />
                                    )}
                                </span>
                            ),
                            'data-attr': 'vision-highlight-picks-mode-picks',
                        },
                        {
                            value: 'recordings',
                            label: 'All recordings',
                            'data-attr': 'vision-highlight-picks-mode-recordings',
                        },
                    ]}
                />
                {onCollapse && effectiveListMode === 'picks' && (
                    <LemonButton
                        icon={<IconSidebarClose className="rotate-180" />}
                        onClick={onCollapse}
                        tooltip="Collapse playlist"
                        size="xsmall"
                        data-attr="collapse-playlist"
                    />
                )}
            </div>
            {effectiveListMode === 'picks' ? <HighlightPicksList /> : recordingsList}
        </>
    )
}
