import { IconExternal, IconLock, IconNotebook } from '@posthog/icons'
import {
    Button,
    Card,
    CardContent,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    SkeletonText,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { SpaceContextApi } from 'products/signals/frontend/generated/api.schemas'

import { SpaceMarkdown } from '../components/SpaceMarkdown'
import type { SpaceId } from '../spaceTypes'
import { captureSpaceContextEditOpened } from './spaceContextAnalytics'
import type { SpaceContextErrorKind } from './spaceContextUtils'

export interface SpaceContextDocumentBodyProps {
    spaceId: SpaceId
    context: SpaceContextApi | null
    editUrl: string | null
    loading: boolean
    showLoading: boolean
    errorKind: SpaceContextErrorKind | null
    errorMessage: string | null
    onRetry: () => void
}

export function SpaceContextDocumentBody({
    spaceId,
    context,
    editUrl,
    loading,
    showLoading,
    errorKind,
    errorMessage,
    onRetry,
}: SpaceContextDocumentBodyProps): JSX.Element | null {
    if (showLoading) {
        return (
            <Card aria-busy="true" aria-label="Loading context document" data-attr="inbox-space-context-loading">
                <CardContent>
                    <SkeletonText lines={5} />
                </CardContent>
            </Card>
        )
    }

    if (errorKind === 'restricted') {
        return (
            <Empty className="py-8" data-attr="inbox-space-context-restricted">
                <EmptyHeader>
                    <EmptyMedia variant="icon">
                        <IconLock />
                    </EmptyMedia>
                    <EmptyTitle>You don’t have access to this context document</EmptyTitle>
                    <EmptyDescription>
                        The notebook behind this space’s context is restricted. Ask a project admin or the notebook’s
                        owner for access.
                    </EmptyDescription>
                </EmptyHeader>
            </Empty>
        )
    }

    if (errorKind === 'error') {
        return (
            <Empty className="py-8" data-attr="inbox-space-context-error">
                <EmptyHeader>
                    <EmptyTitle>Context document didn’t load</EmptyTitle>
                    <EmptyDescription>{errorMessage ?? 'Check your connection and try again.'}</EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button variant="outline" loading={loading} onClick={onRetry} data-attr="inbox-space-context-retry">
                        Try again
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    if (context === null) {
        return null
    }

    if (context.markdown.trim().length === 0) {
        return (
            <Empty className="py-8" data-attr="inbox-space-context-empty">
                <EmptyHeader>
                    <EmptyMedia variant="icon">
                        <IconNotebook />
                    </EmptyMedia>
                    <EmptyTitle>Context document is empty</EmptyTitle>
                    <EmptyDescription>
                        Add notes on what this space covers, where the code lives, and what scouts should pay attention
                        to.
                    </EmptyDescription>
                </EmptyHeader>
                {editUrl && (
                    <EmptyContent>
                        <Button
                            variant="outline"
                            nativeButton={false}
                            render={
                                <LinkPrimitive
                                    to={editUrl}
                                    onClickCapture={() =>
                                        captureSpaceContextEditOpened(spaceId, context.notebook_short_id)
                                    }
                                />
                            }
                            data-attr="inbox-space-context-empty-edit"
                        >
                            Edit in notebook
                            <IconExternal />
                        </Button>
                    </EmptyContent>
                )}
            </Empty>
        )
    }

    return (
        <Card data-attr="inbox-space-context-document">
            <CardContent>
                <SpaceMarkdown markdown={context.markdown} />
            </CardContent>
        </Card>
    )
}
