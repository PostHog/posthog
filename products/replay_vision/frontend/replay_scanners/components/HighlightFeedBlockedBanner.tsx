import { useActions } from 'kea'
import { router } from 'kea-router'

import { LemonBanner } from '@posthog/lemon-ui'

import { HIGHLIGHT_FEED_BLOCKS, type HighlightFeedBlockReason } from '../highlightFeedEmptyState'

/** Sits above cards that are still in the window, to say the feed will not get new ones and why. */
export function HighlightFeedBlockedBanner({ reason }: { reason: HighlightFeedBlockReason }): JSX.Element {
    const { push } = useActions(router)
    const block = HIGHLIGHT_FEED_BLOCKS[reason]
    return (
        <LemonBanner
            type="warning"
            action={
                block.action
                    ? {
                          children: block.action.label,
                          onClick: () => block.action && push(block.action.url()),
                          'data-attr': block.action.bannerDataAttr,
                      }
                    : undefined
            }
        >
            <p className="font-semibold m-0">New sessions aren't being scanned</p>
            <p className="m-0">
                {block.cause} {block.fix}
            </p>
        </LemonBanner>
    )
}
