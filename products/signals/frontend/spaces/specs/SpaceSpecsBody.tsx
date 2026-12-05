import { IconDocument, IconLock, IconPlus } from '@posthog/icons'
import {
    Button,
    CardGroup,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    Heading,
    Skeleton,
    Text,
} from '@posthog/quill'

import type { SignalSpaceSpecStateEnumApi, SpaceSpecApi } from 'products/signals/frontend/generated/api.schemas'

import { SpaceSpecRow } from './SpaceSpecRow'
import { isSpecUpdating, type SpaceSpecViewFilter, type SpecGroup } from './specUtils'

export interface SpaceSpecsBodyProps {
    specsCount: number
    specsLoaded: boolean
    specsLoading: boolean
    specsResponseLoading: boolean
    specsUnavailable: boolean
    specsForbidden: boolean
    specsErrorStatus: number | null
    groupedSpecs: SpecGroup[]
    viewFilter: SpaceSpecViewFilter
    updatingSpecIds: Record<string, boolean>
    onRetry: () => void
    onShowAll: () => void
    onShowDismissed: () => void
    onOpenCreate: () => void
    onOpenSpec: (specId: string) => void
    onTransitionState: (specId: string, nextState: SignalSpaceSpecStateEnumApi) => void
    onCopyPrompt: (spec: SpaceSpecApi) => void
}

export function SpaceSpecsBody({
    specsCount,
    specsLoaded,
    specsLoading,
    specsResponseLoading,
    specsUnavailable,
    specsForbidden,
    specsErrorStatus,
    groupedSpecs,
    viewFilter,
    updatingSpecIds,
    onRetry,
    onShowAll,
    onShowDismissed,
    onOpenCreate,
    onOpenSpec,
    onTransitionState,
    onCopyPrompt,
}: SpaceSpecsBodyProps): JSX.Element {
    const renderUnavailable = (): JSX.Element => {
        if (specsForbidden) {
            return (
                <Empty className="py-12" data-attr="inbox-space-specs-forbidden">
                    <EmptyHeader>
                        <EmptyMedia variant="icon">
                            <IconLock />
                        </EmptyMedia>
                        <EmptyTitle>You do not have access to these specs</EmptyTitle>
                        <EmptyDescription>Ask a project admin for access to view specs in this space.</EmptyDescription>
                    </EmptyHeader>
                </Empty>
            )
        }
        if (specsErrorStatus === 404) {
            return (
                <Empty className="py-12" data-attr="inbox-space-specs-not-found">
                    <EmptyHeader>
                        <EmptyTitle>Space not found</EmptyTitle>
                        <EmptyDescription>
                            This space may have been deleted or belongs to another project.
                        </EmptyDescription>
                    </EmptyHeader>
                </Empty>
            )
        }
        return (
            <Empty className="py-12" data-attr="inbox-space-specs-error">
                <EmptyHeader>
                    <EmptyTitle>Specs didn’t load</EmptyTitle>
                    <EmptyDescription>Check your connection and try again.</EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        type="button"
                        variant="outline"
                        loading={specsResponseLoading}
                        onClick={onRetry}
                        data-attr="inbox-space-specs-retry"
                    >
                        Try again
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    const renderFilteredEmpty = (): JSX.Element => {
        if (viewFilter === 'needs_you') {
            return (
                <Empty className="py-12" data-attr="inbox-space-specs-empty-needs-you">
                    <EmptyHeader>
                        <EmptyTitle>Nothing waiting on you</EmptyTitle>
                        <EmptyDescription>
                            Proposed specs from scouts will appear here for you to accept or dismiss.
                        </EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button
                            type="button"
                            variant="outline"
                            onClick={onShowAll}
                            data-attr="inbox-space-specs-show-all"
                        >
                            Show all specs
                        </Button>
                    </EmptyContent>
                </Empty>
            )
        }
        return (
            <Empty className="py-12" data-attr="inbox-space-specs-empty-active">
                <EmptyHeader>
                    <EmptyTitle>No active specs</EmptyTitle>
                    <EmptyDescription>
                        Every spec in this space is dismissed. Show dismissed specs or write a new one.
                    </EmptyDescription>
                </EmptyHeader>
                <EmptyContent className="flex flex-wrap items-center justify-center gap-2">
                    <Button
                        type="button"
                        variant="outline"
                        onClick={onShowDismissed}
                        data-attr="inbox-space-specs-show-dismissed"
                    >
                        Show dismissed
                    </Button>
                    <Button
                        type="button"
                        variant="primary"
                        onClick={onOpenCreate}
                        data-attr="inbox-space-specs-new-empty"
                    >
                        <IconPlus />
                        New spec
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    if (specsLoading && !specsLoaded) {
        return (
            <div
                className="flex flex-col gap-2"
                aria-busy="true"
                aria-label="Loading specs"
                data-attr="inbox-space-specs-loading"
            >
                {[0, 1, 2, 3].map((row) => (
                    <Skeleton key={row} className="h-16 w-full rounded-md" />
                ))}
            </div>
        )
    }

    if (specsUnavailable && !specsLoaded) {
        return renderUnavailable()
    }

    if (specsCount === 0) {
        return (
            <Empty className="py-12" data-attr="inbox-space-specs-empty">
                <EmptyHeader>
                    <EmptyMedia variant="icon">
                        <IconDocument />
                    </EmptyMedia>
                    <EmptyTitle>No specs yet</EmptyTitle>
                    <EmptyDescription>
                        Write a spec to describe something to build in this space, or accept one proposed by a scout.
                    </EmptyDescription>
                </EmptyHeader>
                <EmptyContent>
                    <Button
                        type="button"
                        variant="primary"
                        onClick={onOpenCreate}
                        data-attr="inbox-space-specs-new-empty"
                    >
                        <IconPlus />
                        New spec
                    </Button>
                </EmptyContent>
            </Empty>
        )
    }

    if (groupedSpecs.length === 0) {
        return renderFilteredEmpty()
    }

    return (
        <div className="flex flex-col gap-5" data-attr="inbox-space-specs-groups">
            {groupedSpecs.map((group) => (
                <section
                    key={group.state}
                    className="flex flex-col gap-2"
                    aria-labelledby={`space-specs-group-${group.state}`}
                    data-attr={`inbox-space-specs-group-${group.state}`}
                >
                    <div className="flex items-center gap-2">
                        <Heading size="sm" render={<h2 id={`space-specs-group-${group.state}`} className="m-0" />}>
                            {group.label}
                        </Heading>
                        <Text size="xs" variant="muted" render={<span className="tabular-nums" />}>
                            {group.specs.length}
                        </Text>
                    </div>
                    <CardGroup>
                        {group.specs.map((spec) => (
                            <SpaceSpecRow
                                key={spec.id}
                                spec={spec}
                                updating={isSpecUpdating(updatingSpecIds, spec.id)}
                                onOpen={onOpenSpec}
                                onTransitionState={onTransitionState}
                                onCopyPrompt={onCopyPrompt}
                            />
                        ))}
                    </CardGroup>
                </section>
            ))}
        </div>
    )
}
