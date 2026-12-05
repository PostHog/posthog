import { IconLock } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Separator,
    Skeleton,
} from '@posthog/quill'

import type { SpaceSpecDetailApi } from 'products/signals/frontend/generated/api.schemas'

import { SpaceSpecDrawerDetail } from './SpaceSpecDrawerDetail'

export interface SpaceSpecDrawerBodyProps {
    actionError: string | null
    resolving: boolean
    forbidden: boolean
    notFound: boolean
    detailError: string | null
    detail: SpaceSpecDetailApi | null
    onClose: () => void
    onRetry: () => void
}

export function SpaceSpecDrawerBody({
    actionError,
    resolving,
    forbidden,
    notFound,
    detailError,
    detail,
    onClose,
    onRetry,
}: SpaceSpecDrawerBodyProps): JSX.Element {
    const renderContent = (): JSX.Element | null => {
        if (resolving) {
            return (
                <div
                    className="flex flex-col gap-4"
                    aria-busy="true"
                    aria-label="Loading spec"
                    data-attr="inbox-space-spec-drawer-loading"
                >
                    <div className="flex flex-col gap-2">
                        <Skeleton className="h-4 w-48 rounded-md" />
                        <Skeleton className="h-4 w-56 rounded-md" />
                        <Skeleton className="h-4 w-64 rounded-md" />
                    </div>
                    <Separator />
                    <div className="flex flex-col gap-2">
                        <Skeleton className="h-4 w-full rounded-md" />
                        <Skeleton className="h-4 w-11/12 rounded-md" />
                        <Skeleton className="h-4 w-4/5 rounded-md" />
                        <Skeleton className="h-4 w-3/4 rounded-md" />
                    </div>
                </div>
            )
        }
        if (forbidden) {
            return (
                <Empty className="py-10" data-attr="inbox-space-spec-drawer-forbidden">
                    <EmptyHeader>
                        <EmptyMedia variant="icon">
                            <IconLock />
                        </EmptyMedia>
                        <EmptyTitle>This spec is restricted</EmptyTitle>
                        <EmptyDescription>
                            You don’t have access to the notebook behind this spec. Ask the notebook owner or a project
                            admin for access.
                        </EmptyDescription>
                    </EmptyHeader>
                </Empty>
            )
        }
        if (notFound) {
            return (
                <Empty className="py-10" data-attr="inbox-space-spec-drawer-not-found">
                    <EmptyHeader>
                        <EmptyTitle>Spec not found</EmptyTitle>
                        <EmptyDescription>
                            This spec may have been deleted or belongs to another space.
                        </EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button type="button" variant="outline" onClick={onClose}>
                            Close
                        </Button>
                    </EmptyContent>
                </Empty>
            )
        }
        if (detailError) {
            return (
                <Empty className="py-10" data-attr="inbox-space-spec-drawer-error">
                    <EmptyHeader>
                        <EmptyTitle>This spec didn’t load</EmptyTitle>
                        <EmptyDescription>{detailError}</EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button
                            type="button"
                            variant="outline"
                            onClick={onRetry}
                            data-attr="inbox-space-spec-drawer-retry"
                        >
                            Try again
                        </Button>
                    </EmptyContent>
                </Empty>
            )
        }
        return detail ? <SpaceSpecDrawerDetail detail={detail} /> : null
    }

    return (
        /* Ignore swipe gestures inside the body so text selection and links stay usable. */
        <div className="flex flex-col gap-4 py-4" data-base-ui-swipe-ignore>
            {actionError && (
                <Callout tone="destructive" role="alert" data-attr="inbox-space-spec-drawer-action-error">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>{actionError}</CalloutDescription>
                    </CalloutContent>
                </Callout>
            )}
            {renderContent()}
        </div>
    )
}
