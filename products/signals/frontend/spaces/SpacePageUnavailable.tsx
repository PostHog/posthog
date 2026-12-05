import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { SPACES_LABEL } from './selfDrivingSpaces'
import { inboxSpacesUrl } from './spaceUrls'

export interface SpacePageUnavailableProps {
    missing: boolean
    forbidden: boolean
    loading: boolean
    onRetry: () => void
}

export function SpacePageUnavailable({ missing, forbidden, loading, onRetry }: SpacePageUnavailableProps): JSX.Element {
    if (missing) {
        return (
            <Empty className="py-12">
                <EmptyHeader>
                    <EmptyTitle>Space not found</EmptyTitle>
                    <EmptyDescription>
                        We couldn’t find this space in this project. Check that you have the right project selected.
                    </EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={inboxSpacesUrl()} />}
                        data-attr="inbox-space-missing-back"
                    >
                        Back to {SPACES_LABEL.toLowerCase()}
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    return (
        <Empty className="py-12">
            <EmptyHeader>
                <EmptyTitle>{forbidden ? 'You don’t have access to this space' : 'This space didn’t load'}</EmptyTitle>
                <EmptyDescription>
                    {forbidden
                        ? 'Ask a project admin if you should be able to view it.'
                        : 'Check your connection and try again.'}
                </EmptyDescription>
            </EmptyHeader>
            {!forbidden && (
                <EmptyContent>
                    <Button variant="outline" loading={loading} onClick={onRetry} data-attr="inbox-space-retry">
                        Try again
                    </Button>
                </EmptyContent>
            )}
        </Empty>
    )
}
