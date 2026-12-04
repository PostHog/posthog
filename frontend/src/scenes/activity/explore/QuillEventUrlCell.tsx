import { IconExternal } from '@posthog/icons'
import { Button } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

/** A URL value in the events table: one line, cut off at the column's cap, with the full URL in a tooltip. */
export function QuillEventUrlCell({ url }: { url: string }): JSX.Element {
    return (
        // max-w-80 caps the column, so a long URL does not push the other columns off screen.
        <div className="flex min-w-0 max-w-80">
            <Button
                variant="link-foreground"
                size="sm"
                nativeButton={false}
                left
                // A URL has no spaces to wrap at, so it breaks anywhere rather than running off the tooltip.
                tooltip={<span className="break-all">{url}</span>}
                render={<LinkPrimitive to={url} target="_blank" />}
                className="min-w-0 max-w-full"
            >
                <span className="truncate">{url}</span>
                <IconExternal data-icon="inline-end" />
            </Button>
        </div>
    )
}
