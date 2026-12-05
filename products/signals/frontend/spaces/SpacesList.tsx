import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { IconArrowRight, IconFolderOpen, IconPlus, IconSparkles } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
    CardGroup,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Skeleton,
    Spinner,
    Text,
    TooltipProvider,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { SpaceSetupStatusEnumApi } from 'products/signals/frontend/generated/api.schemas'

import { CreateSpaceDialog } from './CreateSpaceDialog'
import { createSpaceLogic } from './createSpaceLogic'
import { SPACES_LABEL, useSelfDrivingSpacesEnabled } from './selfDrivingSpaces'
import { SpaceListRow } from './SpaceListRow'
import { spacesListLogic } from './spacesListLogic'
import { inboxSpaceUrl } from './spaceUrls'

export interface SpacesListProps {
    visible?: boolean
}

export function SpacesList({ visible = true }: SpacesListProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const {
        spaces,
        spacesCount,
        spacesLoaded,
        spacesLoading,
        spacesResponseLoading,
        spacesUnavailable,
        setupStarting,
        setupStatus,
        isSetupRunning,
        setupError,
    } = useValues(spacesListLogic)
    const { loadSpaces, startFirstSpaceSetup, setListVisible } = useActions(spacesListLogic)
    const { openDialog } = useActions(createSpaceLogic)

    useEffect(() => {
        if (!spacesEnabled) {
            return
        }
        setListVisible(visible)
        return () => setListVisible(false)
    }, [spacesEnabled, visible, setListVisible])

    if (!spacesEnabled) {
        return null
    }

    const setupBusy = setupStarting || isSetupRunning
    const createdSpaceId =
        setupStatus?.status === SpaceSetupStatusEnumApi.Done && setupStatus.space_id ? setupStatus.space_id : null

    return (
        <TooltipProvider>
            <div
                className="@container/spaces-list mx-auto flex w-full max-w-4xl flex-col gap-4 px-4 py-5"
                data-quill
                data-attr="inbox-spaces-list"
            >
                {(!spacesLoaded && !spacesUnavailable) || (spacesLoading && !spaces.length) ? (
                    <div className="flex flex-col gap-2" aria-busy="true" aria-label={`Loading ${SPACES_LABEL}`}>
                        {[0, 1, 2, 3].map((row) => (
                            <Skeleton key={row} className="h-14 w-full rounded-md" />
                        ))}
                    </div>
                ) : spacesUnavailable && !spaces.length ? (
                    <Empty className="py-12">
                        <EmptyHeader>
                            <EmptyTitle>Spaces didn’t load</EmptyTitle>
                            <EmptyDescription>Check your connection and try again.</EmptyDescription>
                        </EmptyHeader>
                        <EmptyContent>
                            <Button
                                variant="outline"
                                loading={spacesResponseLoading}
                                onClick={() => loadSpaces()}
                                data-attr="inbox-spaces-retry"
                            >
                                Try again
                            </Button>
                        </EmptyContent>
                    </Empty>
                ) : spaces.length === 0 ? (
                    <div className="flex flex-col gap-4">
                        <Empty className="py-12">
                            <EmptyHeader>
                                <EmptyMedia variant="icon">
                                    <IconFolderOpen />
                                </EmptyMedia>
                                <EmptyTitle>No spaces yet</EmptyTitle>
                                <EmptyDescription>
                                    A space groups one area of your product with its goals, scouts, reports, and specs.
                                    Scouts that run in a space read its context and file their reports here.
                                </EmptyDescription>
                            </EmptyHeader>
                            <EmptyContent className="flex flex-wrap items-center justify-center gap-2">
                                <Button
                                    variant="primary"
                                    loading={setupBusy}
                                    onClick={() => startFirstSpaceSetup()}
                                    data-attr="inbox-spaces-setup-first"
                                >
                                    <IconSparkles />
                                    Set one up for me
                                </Button>
                                <Button
                                    variant="outline"
                                    onClick={() => openDialog('empty_state')}
                                    data-attr="inbox-spaces-new-empty"
                                >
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
                                        A scout is reviewing your project activity to create a space with goals,
                                        context, and scouts.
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
                                        onClick={() => startFirstSpaceSetup()}
                                        data-attr="inbox-spaces-setup-retry"
                                    >
                                        Try again
                                    </Button>
                                    <Button
                                        variant="outline"
                                        onClick={() => openDialog('empty_state')}
                                        data-attr="inbox-spaces-setup-error-new"
                                    >
                                        <IconPlus />
                                        New space
                                    </Button>
                                </CalloutActions>
                            </Callout>
                        )}
                    </div>
                ) : (
                    <section className="flex flex-col gap-2" aria-label={SPACES_LABEL}>
                        {spacesUnavailable && (
                            <Callout tone="destructive" role="alert" data-attr="inbox-spaces-refresh-error">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>
                                        Couldn’t refresh spaces. Check your connection and try again.
                                    </CalloutDescription>
                                </CalloutContent>
                                <CalloutActions>
                                    <Button
                                        variant="outline"
                                        size="sm"
                                        loading={spacesResponseLoading}
                                        onClick={() => loadSpaces()}
                                        data-attr="inbox-spaces-retry"
                                    >
                                        Try again
                                    </Button>
                                </CalloutActions>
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
                                        variant="outline"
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
                        <div className="flex items-center justify-between gap-2">
                            <Text size="xs" variant="muted" render={<p className="m-0 tabular-nums" />}>
                                <span>{spacesCount}</span> <span>{spacesCount === 1 ? 'space' : 'spaces'}</span>
                            </Text>
                        </div>
                        <CardGroup>
                            {spaces.map((space) => (
                                <SpaceListRow key={space.id} space={space} />
                            ))}
                        </CardGroup>
                    </section>
                )}
            </div>
            <CreateSpaceDialog />
        </TooltipProvider>
    )
}
