import { useActions, useValues } from 'kea'

import { LemonButton } from '@posthog/lemon-ui'

import { RECORDINGS_BLOCK_CAUSE } from '../../logics/replayRecordingsLogic'
import { HIGHLIGHT_FEED_BLOCKS, type HighlightFeedEmptyReason, isHighlightFeedBlock } from '../highlightFeedEmptyState'
import { feedWindowPhrase, longerFeedWindow, highlightFeedLogic } from '../highlightFeedLogic'
import { HighlightFeedIntro } from './HighlightFeedIntro'

function DashedNote({ children }: { children: React.ReactNode }): JSX.Element {
    return (
        <div className="flex flex-col items-center gap-2 text-sm text-secondary border border-dashed rounded p-6 text-center">
            {children}
        </div>
    )
}

/**
 * The one screen the Highlights tab shows when it has no clips. Each reason gets the next step
 * that would actually fill the feed, so a reader is never told to wait on scanners that cannot run.
 */
export function HighlightFeedEmptyState({ reason }: { reason: HighlightFeedEmptyReason }): JSX.Element {
    const { setDateFrom } = useActions(highlightFeedLogic)
    const { dateFrom } = useValues(highlightFeedLogic)

    if (reason === 'no-scanners') {
        return <HighlightFeedIntro />
    }

    // The recordings banner above the tabs carries the fix, so the note only names the cause.
    if (reason === 'replay-off' || reason === 'no-recordings') {
        return (
            <DashedNote>
                <span>No sessions to show. {RECORDINGS_BLOCK_CAUSE[reason]}.</span>
            </DashedNote>
        )
    }

    if (isHighlightFeedBlock(reason)) {
        const block = HIGHLIGHT_FEED_BLOCKS[reason]
        return (
            <DashedNote>
                <span>No sessions to show. {block.cause}</span>
                {block.action && (
                    <LemonButton
                        type="secondary"
                        size="small"
                        to={block.action.url()}
                        data-attr={block.action.dataAttr}
                    >
                        {block.action.label}
                    </LemonButton>
                )}
            </DashedNote>
        )
    }

    const inWindow = feedWindowPhrase(dateFrom)

    const longerWindow = longerFeedWindow(dateFrom)
    return (
        <DashedNote>
            <span>No sessions stood out {inWindow}.</span>
            {longerWindow && (
                <LemonButton
                    type="secondary"
                    size="small"
                    onClick={() => setDateFrom(longerWindow.value)}
                    data-attr="vision-highlight-feed-longer-window"
                >
                    Show {longerWindow.label.toLowerCase()}
                </LemonButton>
            )}
        </DashedNote>
    )
}
