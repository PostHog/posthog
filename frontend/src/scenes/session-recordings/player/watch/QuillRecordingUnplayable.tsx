import * as construction2Png from '@posthog/brand/hoggies/png/construction-2'
import * as stopPng from '@posthog/brand/hoggies/png/stop'
import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyMedia, EmptyTitle } from '@posthog/quill'

import { pngHoggie } from 'lib/brand/hoggies'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

const HedgehogConstruction2 = pngHoggie(construction2Png)
const HedgehogStop = pngHoggie(stopPng)

export function QuillRecordingUnplayable({
    stillIngesting,
    onReload,
}: {
    stillIngesting: boolean
    onReload: () => void
}): JSX.Element {
    return (
        <Empty className="border-none">
            <EmptyHeader>
                <EmptyMedia>
                    {stillIngesting ? (
                        <HedgehogConstruction2 className="h-40" />
                    ) : (
                        <HedgehogStop height={160} width={160} />
                    )}
                </EmptyMedia>
                <EmptyTitle>
                    {stillIngesting ? "We're still working on it" : "This recording can't be played"}
                </EmptyTitle>
                <EmptyDescription>
                    {stillIngesting ? (
                        "This recording hasn't been fully ingested yet. It should be ready to watch in a few minutes."
                    ) : (
                        <>
                            The snapshot of the screen taken when this recording started never reached PostHog, so there
                            is nothing to play back. This usually happens when the browser is closed or goes offline
                            before the recording finishes uploading.{' '}
                            <Button
                                variant="link"
                                size="inline"
                                render={
                                    <LinkPrimitive
                                        to="https://posthog.com/docs/session-replay/troubleshooting"
                                        target="_blank"
                                    />
                                }
                            >
                                Learn more
                            </Button>
                        </>
                    )}
                </EmptyDescription>
            </EmptyHeader>
            <EmptyContent>
                <Button
                    variant="outline"
                    data-attr={stillIngesting ? 'player-error-retry-load-still-working' : 'player-error-retry-load'}
                    onClick={onReload}
                >
                    Reload
                </Button>
            </EmptyContent>
        </Empty>
    )
}
