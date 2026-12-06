import { Button, Text } from '@posthog/quill'

export type SpaceFilterMenuStatus = 'loading' | 'error' | 'refresh-error' | 'empty' | null

export interface SpaceFilterSubMenuStatusProps {
    status: SpaceFilterMenuStatus
    spacesResponseLoading: boolean
    onRetry: () => void
}

export function SpaceFilterSubMenuStatus({
    status,
    spacesResponseLoading,
    onRetry,
}: SpaceFilterSubMenuStatusProps): JSX.Element | null {
    switch (status) {
        case 'loading':
            return (
                <Text
                    size="xs"
                    variant="muted"
                    role="status"
                    render={<div className="px-2 py-1.5" />}
                    data-attr="inbox-space-filter-loading"
                >
                    Loading spaces…
                </Text>
            )
        case 'error':
            return (
                <div
                    className="flex items-center justify-between gap-2 px-2 py-1.5"
                    data-attr="inbox-space-filter-error"
                >
                    <Text size="xs" variant="muted" render={<span />}>
                        Couldn&apos;t load spaces.
                    </Text>
                    <Button
                        size="sm"
                        variant="outline"
                        loading={spacesResponseLoading}
                        onClick={onRetry}
                        data-attr="inbox-space-filter-retry"
                    >
                        Try again
                    </Button>
                </div>
            )
        case 'refresh-error':
            return (
                <div
                    className="flex items-center justify-between gap-2 px-2 py-1.5"
                    role="alert"
                    data-attr="inbox-space-filter-refresh-error"
                >
                    <Text size="xs" variant="muted" render={<span />}>
                        Couldn&apos;t refresh spaces.
                    </Text>
                    <Button
                        size="sm"
                        variant="outline"
                        loading={spacesResponseLoading}
                        onClick={onRetry}
                        data-attr="inbox-space-filter-retry"
                    >
                        Try again
                    </Button>
                </div>
            )
        case 'empty':
            return (
                <Text
                    size="xs"
                    variant="muted"
                    render={<div className="px-2 py-1.5" />}
                    data-attr="inbox-space-filter-empty"
                >
                    No spaces yet
                </Text>
            )
        default:
            return null
    }
}
