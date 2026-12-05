import { useActions, useValues } from 'kea'

import {
    IconCheck,
    IconChevronLeft,
    IconChevronRight,
    IconCopy,
    IconEllipsis,
    IconExternal,
    IconLock,
    IconX,
} from '@posthog/icons'
import {
    Badge,
    Button,
    Callout,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Drawer,
    DrawerBody,
    DrawerClose,
    DrawerContent,
    DrawerFooter,
    DrawerHeader,
    DrawerTitle,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Separator,
    Skeleton,
    Text,
    useDirection,
} from '@posthog/quill'

import { TZLabel } from 'lib/components/TZLabel'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import {
    SignalSpaceSpecStateEnumApi,
    type SpaceSpecApi,
    SpaceSpecProposerKindEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { useInboxReportDetailUrl } from '../../inbox/utils/inboxReportUrls'
import { SpaceMarkdown } from '../components/SpaceMarkdown'
import { spaceUserDisplayName } from '../spaceErrors'
import type { SpaceId } from '../spaceTypes'
import { spaceNotebookUrl } from '../spaceUrls'
import { captureSpaceSpecNotebookOpened } from './spaceSpecsAnalytics'
import { spaceSpecsLogic } from './spaceSpecsLogic'
import { SpecStateBadge } from './SpecStateBadge'
import { formatReportStatusLabel } from './specUtils'

export interface SpaceSpecDrawerProps {
    spaceId: SpaceId
}

export function SpaceSpecDrawer({ spaceId }: SpaceSpecDrawerProps): JSX.Element {
    const direction = useDirection()
    const reportUrl = useInboxReportDetailUrl()
    const logic = spaceSpecsLogic({ spaceId })
    const {
        selectedSpecId,
        selectedSpecSummary,
        currentSpecDetail,
        specDetailResolving,
        specDetailForbidden,
        isSelectedSpecNotFound,
        specDetailError,
        previousSpecId,
        nextSpecId,
        updatingSpecIds,
        actionError,
    } = useValues(logic)
    const { closeSpec, openPreviousSpec, openNextSpec, retrySpecDetail, transitionSpecState, copySpecPrompt } =
        useActions(logic)

    const open = Boolean(selectedSpecId)
    const spec: SpaceSpecApi | null = currentSpecDetail ?? selectedSpecSummary
    const updating = Boolean(
        spec && Object.prototype.hasOwnProperty.call(updatingSpecIds, spec.id) && updatingSpecIds[spec.id]
    )
    const swipeDirection = direction === 'rtl' ? 'left' : 'right'

    const renderStateActions = (activeSpec: SpaceSpecApi): JSX.Element | null => {
        switch (activeSpec.state) {
            case SignalSpaceSpecStateEnumApi.Proposed:
                return (
                    <div className="flex flex-wrap items-center gap-2">
                        <Button
                            type="button"
                            variant="outline"
                            disabledReason={updating ? 'Updating spec' : undefined}
                            onClick={() =>
                                transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Dismissed, 'drawer')
                            }
                            data-attr="inbox-space-spec-drawer-dismiss"
                        >
                            <IconX />
                            Dismiss
                        </Button>
                        <Button
                            type="button"
                            variant="primary"
                            loading={updating}
                            onClick={() =>
                                transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Draft, 'drawer')
                            }
                            data-attr="inbox-space-spec-drawer-accept"
                        >
                            <IconCheck />
                            Accept
                        </Button>
                    </div>
                )
            case SignalSpaceSpecStateEnumApi.Draft:
                return (
                    <div className="flex flex-wrap items-center gap-2">
                        <Button
                            type="button"
                            variant="outline"
                            disabledReason={updating ? 'Updating spec' : undefined}
                            onClick={() =>
                                transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Dismissed, 'drawer')
                            }
                            data-attr="inbox-space-spec-drawer-dismiss"
                        >
                            <IconX />
                            Dismiss
                        </Button>
                        <Button
                            type="button"
                            variant="primary"
                            loading={updating}
                            onClick={() =>
                                transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Ready, 'drawer')
                            }
                            data-attr="inbox-space-spec-drawer-mark-ready"
                        >
                            Mark ready
                        </Button>
                    </div>
                )
            case SignalSpaceSpecStateEnumApi.Ready:
                return (
                    <div className="flex flex-wrap items-center gap-2">
                        <DropdownMenu>
                            <DropdownMenuTrigger
                                render={
                                    <Button
                                        type="button"
                                        size="icon"
                                        variant="outline"
                                        aria-label="More actions"
                                        tooltip="More actions"
                                        disabledReason={updating ? 'Updating spec' : undefined}
                                        data-attr="inbox-space-spec-drawer-more"
                                    />
                                }
                            >
                                <IconEllipsis />
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                                <DropdownMenuItem
                                    onClick={() =>
                                        transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Draft, 'drawer')
                                    }
                                    data-attr="inbox-space-spec-drawer-back-to-draft"
                                >
                                    Move back to draft
                                </DropdownMenuItem>
                                <DropdownMenuItem
                                    onClick={() =>
                                        transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Done, 'drawer')
                                    }
                                    data-attr="inbox-space-spec-drawer-mark-done"
                                >
                                    Mark done
                                </DropdownMenuItem>
                            </DropdownMenuContent>
                        </DropdownMenu>
                        <Button
                            type="button"
                            variant="primary"
                            onClick={() => copySpecPrompt(activeSpec, 'drawer')}
                            data-attr="inbox-space-spec-drawer-copy-agent"
                        >
                            <IconCopy />
                            Copy for my agent
                        </Button>
                    </div>
                )
            case SignalSpaceSpecStateEnumApi.Building:
                return (
                    <div className="flex flex-wrap items-center gap-2">
                        <DropdownMenu>
                            <DropdownMenuTrigger
                                render={
                                    <Button
                                        type="button"
                                        size="icon"
                                        variant="outline"
                                        aria-label="More actions"
                                        tooltip="More actions"
                                        disabledReason={updating ? 'Updating spec' : undefined}
                                        data-attr="inbox-space-spec-drawer-more"
                                    />
                                }
                            >
                                <IconEllipsis />
                            </DropdownMenuTrigger>
                            <DropdownMenuContent align="end">
                                <DropdownMenuItem
                                    onClick={() =>
                                        transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Ready, 'drawer')
                                    }
                                    data-attr="inbox-space-spec-drawer-back-to-ready"
                                >
                                    Move back to ready
                                </DropdownMenuItem>
                            </DropdownMenuContent>
                        </DropdownMenu>
                        <Button
                            type="button"
                            variant="primary"
                            loading={updating}
                            onClick={() =>
                                transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Done, 'drawer')
                            }
                            data-attr="inbox-space-spec-drawer-mark-done"
                        >
                            <IconCheck />
                            Mark done
                        </Button>
                    </div>
                )
            case SignalSpaceSpecStateEnumApi.Dismissed:
                return (
                    <Button
                        type="button"
                        variant="primary"
                        loading={updating}
                        onClick={() => transitionSpecState(activeSpec.id, SignalSpaceSpecStateEnumApi.Draft, 'drawer')}
                        data-attr="inbox-space-spec-drawer-restore"
                    >
                        Restore to draft
                    </Button>
                )
            default:
                return null
        }
    }

    return (
        <Drawer
            swipeDirection={swipeDirection}
            open={open}
            onOpenChange={(nextOpen) => {
                if (!nextOpen) {
                    closeSpec()
                }
            }}
        >
            <DrawerContent
                className="@container/spec-drawer w-full max-w-lg [&>:last-child]:flex-1"
                data-attr="inbox-space-spec-drawer"
                data-spec-id={selectedSpecId ?? undefined}
            >
                <DrawerHeader className="shrink-0 gap-2 border-b border-border">
                    <div className="flex items-center justify-between gap-2">
                        <div className="flex min-w-0 items-center gap-2">
                            {spec ? (
                                <SpecStateBadge state={spec.state} />
                            ) : specDetailResolving ? (
                                <Skeleton className="h-5 w-16 rounded-full" />
                            ) : null}
                        </div>
                        <div className="flex shrink-0 items-center gap-1">
                            <Button
                                type="button"
                                size="icon-sm"
                                variant="default"
                                aria-label="Previous spec"
                                tooltip="Previous spec"
                                disabledReason={previousSpecId ? undefined : 'No previous spec in this view'}
                                onClick={openPreviousSpec}
                                data-attr="inbox-space-spec-drawer-prev"
                            >
                                <IconChevronLeft />
                            </Button>
                            <Button
                                type="button"
                                size="icon-sm"
                                variant="default"
                                aria-label="Next spec"
                                tooltip="Next spec"
                                disabledReason={nextSpecId ? undefined : 'No next spec in this view'}
                                onClick={openNextSpec}
                                data-attr="inbox-space-spec-drawer-next"
                            >
                                <IconChevronRight />
                            </Button>
                            <DrawerClose
                                data-attr="inbox-space-spec-drawer-close"
                                render={<Button type="button" size="icon-sm" aria-label="Close" tooltip="Close" />}
                            >
                                <IconX />
                            </DrawerClose>
                        </div>
                    </div>
                    {spec ? (
                        <DrawerTitle className="m-0 text-base font-semibold leading-snug break-words">
                            {spec.title}
                        </DrawerTitle>
                    ) : specDetailResolving ? (
                        <Skeleton className="h-6 w-3/4 rounded-md" />
                    ) : (
                        <DrawerTitle className="m-0 text-base font-semibold leading-snug">Spec</DrawerTitle>
                    )}
                </DrawerHeader>

                <DrawerBody>
                    {/* Ignore swipe gestures inside the body so text selection and links stay usable. */}
                    <div className="flex flex-col gap-4 py-4" data-base-ui-swipe-ignore>
                        {actionError && (
                            <Callout tone="destructive" role="alert" data-attr="inbox-space-spec-drawer-action-error">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>{actionError}</CalloutDescription>
                                </CalloutContent>
                            </Callout>
                        )}

                        {specDetailResolving ? (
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
                        ) : specDetailForbidden ? (
                            <Empty className="py-10" data-attr="inbox-space-spec-drawer-forbidden">
                                <EmptyHeader>
                                    <EmptyMedia variant="icon">
                                        <IconLock />
                                    </EmptyMedia>
                                    <EmptyTitle>This spec is restricted</EmptyTitle>
                                    <EmptyDescription>
                                        You don’t have access to the notebook behind this spec. Ask the notebook owner
                                        or a project admin for access.
                                    </EmptyDescription>
                                </EmptyHeader>
                            </Empty>
                        ) : isSelectedSpecNotFound ? (
                            <Empty className="py-10" data-attr="inbox-space-spec-drawer-not-found">
                                <EmptyHeader>
                                    <EmptyTitle>Spec not found</EmptyTitle>
                                    <EmptyDescription>
                                        This spec may have been deleted or belongs to another space.
                                    </EmptyDescription>
                                </EmptyHeader>
                                <EmptyContent>
                                    <Button type="button" variant="outline" onClick={closeSpec}>
                                        Close
                                    </Button>
                                </EmptyContent>
                            </Empty>
                        ) : specDetailError ? (
                            <Empty className="py-10" data-attr="inbox-space-spec-drawer-error">
                                <EmptyHeader>
                                    <EmptyTitle>This spec didn’t load</EmptyTitle>
                                    <EmptyDescription>{specDetailError}</EmptyDescription>
                                </EmptyHeader>
                                <EmptyContent>
                                    <Button
                                        type="button"
                                        variant="outline"
                                        onClick={retrySpecDetail}
                                        data-attr="inbox-space-spec-drawer-retry"
                                    >
                                        Try again
                                    </Button>
                                </EmptyContent>
                            </Empty>
                        ) : currentSpecDetail ? (
                            <>
                                <dl
                                    className="m-0 grid grid-cols-1 gap-y-2.5 text-xs @min-[24rem]/spec-drawer:grid-cols-[7.5rem_1fr] @min-[24rem]/spec-drawer:gap-x-3"
                                    data-attr="inbox-space-spec-properties"
                                >
                                    <dt className="text-muted-foreground">Owner</dt>
                                    <dd className="m-0 min-w-0 break-words [overflow-wrap:anywhere] text-foreground">
                                        {currentSpecDetail.owner
                                            ? spaceUserDisplayName(currentSpecDetail.owner)
                                            : 'Unassigned'}
                                    </dd>

                                    <dt className="text-muted-foreground">Proposed by</dt>
                                    <dd className="m-0 flex min-w-0 flex-wrap items-center gap-1.5 text-foreground">
                                        {currentSpecDetail.proposed_by.kind === SpaceSpecProposerKindEnumApi.Scout && (
                                            <Badge variant="default">Scout</Badge>
                                        )}
                                        <span className="min-w-0 truncate">{currentSpecDetail.proposed_by.name}</span>
                                    </dd>

                                    <dt className="text-muted-foreground">Created</dt>
                                    <dd className="m-0 min-w-0 text-foreground" translate="no">
                                        <TZLabel time={currentSpecDetail.created_at} />
                                    </dd>

                                    <dt className="text-muted-foreground">Evidence</dt>
                                    <dd className="m-0 min-w-0">
                                        {currentSpecDetail.evidence.length === 0 ? (
                                            <Text size="xs" variant="muted" render={<span />}>
                                                No reports cited
                                            </Text>
                                        ) : (
                                            <ul
                                                className="m-0 flex list-none flex-col gap-1.5 p-0"
                                                data-attr="inbox-space-spec-evidence-list"
                                            >
                                                {currentSpecDetail.evidence.map((item) => (
                                                    <li
                                                        key={item.report_id}
                                                        className="flex min-w-0 flex-wrap items-center gap-1.5"
                                                    >
                                                        <Button
                                                            variant="link-foreground"
                                                            size="inline"
                                                            nativeButton={false}
                                                            render={<LinkPrimitive to={reportUrl(item.report_id)} />}
                                                            className="max-w-full truncate text-left text-xs font-medium"
                                                            data-attr="inbox-space-spec-evidence-link"
                                                        >
                                                            {item.title || 'Untitled report'}
                                                        </Button>
                                                        <Badge variant="default">
                                                            {formatReportStatusLabel(item.status)}
                                                        </Badge>
                                                    </li>
                                                ))}
                                            </ul>
                                        )}
                                    </dd>
                                </dl>

                                <Separator />

                                <div data-attr="inbox-space-spec-body">
                                    {currentSpecDetail.body_markdown.trim().length > 0 ? (
                                        <SpaceMarkdown
                                            markdown={currentSpecDetail.body_markdown}
                                            className="[&>:first-child]:mt-0"
                                        />
                                    ) : (
                                        <Text size="xs" variant="muted" render={<p className="m-0" />}>
                                            No body written yet. Open as notebook to write this spec.
                                        </Text>
                                    )}
                                </div>
                            </>
                        ) : null}
                    </div>
                </DrawerBody>

                {currentSpecDetail && !specDetailForbidden && !isSelectedSpecNotFound && (
                    <DrawerFooter className="shrink-0 flex-col-reverse gap-2 border-t border-border p-4 @min-[26rem]/spec-drawer:flex-row @min-[26rem]/spec-drawer:items-center @min-[26rem]/spec-drawer:justify-between">
                        <Button
                            variant="outline"
                            nativeButton={false}
                            render={
                                <LinkPrimitive
                                    to={spaceNotebookUrl(currentSpecDetail.notebook_short_id)}
                                    onClick={() => captureSpaceSpecNotebookOpened(spaceId, currentSpecDetail.id)}
                                />
                            }
                            data-attr="inbox-space-spec-open-notebook"
                        >
                            Open as notebook
                            <IconExternal />
                        </Button>
                        {renderStateActions(currentSpecDetail)}
                    </DrawerFooter>
                )}
            </DrawerContent>
        </Drawer>
    )
}
