import { IconArrowRight, IconFolderOpen, IconPlus, IconSparkles } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Spinner,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { inboxSpaceUrl } from './spaceUrls'

export interface SpacesListEmptyStateProps {
    setupBusy: boolean
    isSetupRunning: boolean
    createdSpaceId: string | null
    setupError: string | null
    onStartSetup: () => void
    onOpenNewSpace: () => void
}

export function SpacesListEmptyState({
    setupBusy,
    isSetupRunning,
    createdSpaceId,
    setupError,
    onStartSetup,
    onOpenNewSpace,
}: SpacesListEmptyStateProps): JSX.Element {
    return (
        <div className="flex flex-col gap-4">
            <Empty className="py-12">
                <EmptyHeader>
                    <EmptyMedia variant="icon">
                        <IconFolderOpen />
                    </EmptyMedia>
                    <EmptyTitle>No spaces yet</EmptyTitle>
                    <EmptyDescription>
                        A space groups one area of your product with its goals, scouts, reports, and specs. Scouts that
                        run in a space read its context and file their reports here.
                    </EmptyDescription>
                </EmptyHeader>
                <EmptyContent className="flex flex-wrap items-center justify-center gap-2">
                    <Button
                        variant="primary"
                        loading={setupBusy}
                        onClick={onStartSetup}
                        data-attr="inbox-spaces-setup-first"
                    >
                        <IconSparkles />
                        Set one up for me
                    </Button>
                    <Button variant="outline" onClick={onOpenNewSpace} data-attr="inbox-spaces-new-empty">
                        <IconPlus />
                        New space
                    </Button>
                </EmptyContent>
            </Empty>

            {isSetupRunning && (
                <Callout tone="info" role="status" data-attr="inbox-spaces-setup-progress">
                    <CalloutIcon>
                        <Spinner />
                    </CalloutIcon>
                    <CalloutContent>
                        <CalloutTitle>Setting up your first space</CalloutTitle>
                        <CalloutDescription>
                            A scout is reviewing your project activity to create a space with goals, context, and
                            scouts.
                        </CalloutDescription>
                    </CalloutContent>
                </Callout>
            )}

            {createdSpaceId && (
                <Callout tone="success" role="status" data-attr="inbox-spaces-setup-done">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutTitle>Your first space is ready</CalloutTitle>
                        <CalloutDescription>
                            Open it to review its goals, context, and attached scouts.
                        </CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button
                            variant="primary"
                            nativeButton={false}
                            render={<LinkPrimitive to={inboxSpaceUrl(createdSpaceId)} />}
                            data-attr="inbox-spaces-setup-open-result"
                        >
                            Open space
                            <IconArrowRight />
                        </Button>
                    </CalloutActions>
                </Callout>
            )}

            {setupError && (
                <Callout tone="destructive" role="alert" data-attr="inbox-spaces-setup-error">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutTitle>Could not set up a space</CalloutTitle>
                        <CalloutDescription>{setupError}</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button
                            variant="primary"
                            loading={setupBusy}
                            onClick={onStartSetup}
                            data-attr="inbox-spaces-setup-retry"
                        >
                            Try again
                        </Button>
                        <Button variant="outline" onClick={onOpenNewSpace} data-attr="inbox-spaces-setup-error-new">
                            <IconPlus />
                            New space
                        </Button>
                    </CalloutActions>
                </Callout>
            )}
        </div>
    )
}
