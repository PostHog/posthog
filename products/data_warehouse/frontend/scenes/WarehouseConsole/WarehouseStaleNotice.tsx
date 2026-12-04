import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

/** Shown next to cached data when the latest refresh failed, so old numbers do not pass as current. */
export function WarehouseStaleNotice({
    onRetry,
    'data-attr': dataAttr,
}: {
    onRetry: () => void
    'data-attr': string
}): JSX.Element {
    return (
        <Callout tone="warning">
            <CalloutIcon />
            <CalloutContent>
                <CalloutDescription>Couldn't refresh. Showing the last loaded data.</CalloutDescription>
            </CalloutContent>
            <CalloutActions>
                <Button variant="outline" onClick={onRetry} data-attr={dataAttr}>
                    Retry
                </Button>
            </CalloutActions>
        </Callout>
    )
}
