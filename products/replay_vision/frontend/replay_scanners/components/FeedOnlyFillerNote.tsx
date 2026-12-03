import { useActions, useValues } from 'kea'

import * as magnifyingPng from '@posthog/brand/hoggies/png/magnifying-glass'
import { LemonButton } from '@posthog/lemon-ui'

import { pngHoggie } from 'lib/brand/hoggies'

import { feedWindowPhrase, highlightFeedLogic, longerFeedWindow } from '../highlightFeedLogic'

const Magnifying = pngHoggie(magnifyingPng)

/** Sits above newest-session cards when nothing stood out, so they aren't read as highlights. */
export function FeedOnlyFillerNote(): JSX.Element {
    const { dateFrom } = useValues(highlightFeedLogic)
    const { setDateFrom } = useActions(highlightFeedLogic)
    const longerWindow = longerFeedWindow(dateFrom)
    return (
        <section className="col-span-full flex min-h-20 items-center gap-4 rounded-lg border bg-surface-primary px-5 py-3">
            <Magnifying className="size-14 shrink-0" />
            <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                <span className="font-semibold">Nothing stood out {feedWindowPhrase(dateFrom)}</span>
                <span className="text-sm text-secondary">
                    Here are the newest sessions your scanners checked instead.
                </span>
            </div>
            {longerWindow && (
                <LemonButton
                    type="primary"
                    onClick={() => setDateFrom(longerWindow.value)}
                    data-attr="vision-highlight-feed-filler-longer-window"
                >
                    Show {longerWindow.label.toLowerCase()}
                </LemonButton>
            )}
        </section>
    )
}
