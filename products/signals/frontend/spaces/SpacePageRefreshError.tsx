import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

export interface SpacePageRefreshErrorProps {
    forbidden: boolean
    loading: boolean
    onRetry: () => void
}

export function SpacePageRefreshError({ forbidden, loading, onRetry }: SpacePageRefreshErrorProps): JSX.Element {
    return (
        <Callout tone="destructive" role="alert" data-attr="inbox-space-refresh-error">
            <CalloutIcon />
            <CalloutContent>
                <CalloutDescription>
                    {forbidden
                        ? 'You don’t have access to refresh this space.'
                        : 'Couldn’t refresh this space. Check your connection and try again.'}
                </CalloutDescription>
            </CalloutContent>
            {!forbidden && (
                <CalloutActions>
                    <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        loading={loading}
                        onClick={onRetry}
                        data-attr="inbox-space-retry"
                    >
                        Try again
                    </Button>
                </CalloutActions>
            )}
        </Callout>
    )
}
