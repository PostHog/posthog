import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

export interface SpaceMemoryLoadMoreErrorCalloutProps {
    error: string
    loadingMore: boolean
    onRetry: () => void
}

export function SpaceMemoryLoadMoreErrorCallout({
    error,
    loadingMore,
    onRetry,
}: SpaceMemoryLoadMoreErrorCalloutProps): JSX.Element {
    return (
        <Callout tone="destructive" role="alert" data-attr="inbox-space-context-memory-load-more-error">
            <CalloutIcon />
            <CalloutContent>
                <CalloutDescription>{error}</CalloutDescription>
            </CalloutContent>
            <CalloutActions>
                <Button variant="outline" loading={loadingMore} onClick={onRetry}>
                    Try again
                </Button>
            </CalloutActions>
        </Callout>
    )
}
