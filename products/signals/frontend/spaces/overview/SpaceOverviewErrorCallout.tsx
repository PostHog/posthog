import { Button, Callout, CalloutActions, CalloutContent, CalloutDescription, CalloutIcon } from '@posthog/quill'

export interface SpaceOverviewErrorCalloutProps {
    dataAttr: string
    description: string
    onRetry?: () => void
    retrying?: boolean
    retryDataAttr?: string
}

export function SpaceOverviewErrorCallout({
    dataAttr,
    description,
    onRetry,
    retrying,
    retryDataAttr,
}: SpaceOverviewErrorCalloutProps): JSX.Element {
    return (
        <Callout tone="destructive" role="alert" data-attr={dataAttr}>
            <CalloutIcon />
            <CalloutContent>
                <CalloutDescription>{description}</CalloutDescription>
            </CalloutContent>
            {onRetry && (
                <CalloutActions>
                    <Button
                        type="button"
                        variant="outline"
                        size="sm"
                        loading={retrying}
                        onClick={onRetry}
                        data-attr={retryDataAttr}
                    >
                        Try again
                    </Button>
                </CalloutActions>
            )}
        </Callout>
    )
}
