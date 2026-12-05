import { useActions, useValues } from 'kea'

import { IconDocument, IconLock, IconPlus } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CardGroup,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyMedia,
    EmptyTitle,
    FilterClearItem,
    FilterMenuTrigger,
    Heading,
    Skeleton,
    Text,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import type { SpaceId } from '../spaceTypes'
import { CreateSpecDialog } from './CreateSpecDialog'
import { SpaceSpecDrawer } from './SpaceSpecDrawer'
import { SpaceSpecRow } from './SpaceSpecRow'
import { spaceSpecsLogic } from './spaceSpecsLogic'
import type { SpaceSpecViewFilter } from './specUtils'

export interface SpaceSpecsTabProps {
    spaceId: SpaceId
}

export function SpaceSpecsTab({ spaceId }: SpaceSpecsTabProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const logic = spaceSpecsLogic({ spaceId })
    const {
        specs,
        specsLoaded,
        specsLoading,
        specsResponseLoading,
        specsUnavailable,
        specsForbidden,
        specsErrorStatus,
        groupedSpecs,
        viewFilter,
        showDismissed,
        proposedCount,
        dismissedCount,
        updatingSpecIds,
    } = useValues(logic)
    const {
        loadSpecs,
        setViewFilter,
        setShowDismissed,
        openSpec,
        openCreateDialog,
        transitionSpecState,
        copySpecPrompt,
    } = useActions(logic)

    if (!spacesEnabled) {
        return null
    }

    const handleFilterChange = (next: string[]): void => {
        const picked = next[0]
        if (picked === 'all' || picked === 'needs_you') {
            setViewFilter(picked as SpaceSpecViewFilter)
        }
    }

    return (
        <div
            className="@container/space-specs flex w-full flex-col gap-4"
            data-quill
            data-attr="inbox-space-specs-tab"
            data-space-id={spaceId}
        >
            <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-center gap-2">
                    <ToggleGroup
                        size="sm"
                        aria-label="Filter specs"
                        value={[viewFilter]}
                        onValueChange={handleFilterChange}
                        data-attr="inbox-space-specs-view-toggle"
                    >
                        <ToggleGroupItem value="all" data-attr="inbox-space-specs-filter-all">
                            All
                        </ToggleGroupItem>
                        <ToggleGroupItem value="needs_you" data-attr="inbox-space-specs-filter-needs-you">
                            <span>Needs you</span>
                            {proposedCount > 0 && (
                                <span className="ml-1 text-muted-foreground tabular-nums">{proposedCount}</span>
                            )}
                        </ToggleGroupItem>
                    </ToggleGroup>

                    <DropdownMenu>
                        <FilterMenuTrigger active={showDismissed} dataAttr="inbox-space-specs-filter-menu" />
                        <DropdownMenuContent align="start" className="min-w-48">
                            <DropdownMenuCheckboxItem
                                checked={showDismissed}
                                onCheckedChange={(checked) => setShowDismissed(Boolean(checked))}
                                data-attr="inbox-space-specs-filter-dismissed"
                            >
                                <span>Show dismissed</span>
                                {dismissedCount > 0 && (
                                    <span className="ml-auto pl-3 text-xs text-muted-foreground tabular-nums">
                                        {dismissedCount}
                                    </span>
                                )}
                            </DropdownMenuCheckboxItem>
                            <FilterClearItem
                                active={showDismissed}
                                onClear={() => setShowDismissed(false)}
                                dataAttr="inbox-space-specs-filter-clear"
                            />
                        </DropdownMenuContent>
                    </DropdownMenu>
                </div>

                <Button
                    type="button"
                    variant="primary"
                    onClick={() => openCreateDialog('toolbar')}
                    data-attr="inbox-space-specs-new"
                >
                    <IconPlus />
                    New spec
                </Button>
            </div>

            {specsUnavailable && specsLoaded && (
                <Callout tone="destructive" role="alert" data-attr="inbox-space-specs-refresh-error">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>
                            {specsForbidden
                                ? 'You don’t have access to refresh specs in this space.'
                                : specsErrorStatus === 404
                                  ? 'Space not found. This space may have been deleted or belongs to another project.'
                                  : 'Couldn’t refresh specs. Check your connection and try again.'}
                        </CalloutDescription>
                    </CalloutContent>
                    {!specsForbidden && specsErrorStatus !== 404 && (
                        <CalloutActions>
                            <Button
                                type="button"
                                variant="outline"
                                size="sm"
                                loading={specsResponseLoading}
                                onClick={() => loadSpecs()}
                                data-attr="inbox-space-specs-retry"
                            >
                                Try again
                            </Button>
                        </CalloutActions>
                    )}
                </Callout>
            )}

            {specsLoading && !specsLoaded ? (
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
            ) : specsUnavailable && !specsLoaded ? (
                specsForbidden ? (
                    <Empty className="py-12" data-attr="inbox-space-specs-forbidden">
                        <EmptyHeader>
                            <EmptyMedia variant="icon">
                                <IconLock />
                            </EmptyMedia>
                            <EmptyTitle>You do not have access to these specs</EmptyTitle>
                            <EmptyDescription>
                                Ask a project admin for access to view specs in this space.
                            </EmptyDescription>
                        </EmptyHeader>
                    </Empty>
                ) : specsErrorStatus === 404 ? (
                    <Empty className="py-12" data-attr="inbox-space-specs-not-found">
                        <EmptyHeader>
                            <EmptyTitle>Space not found</EmptyTitle>
                            <EmptyDescription>
                                This space may have been deleted or belongs to another project.
                            </EmptyDescription>
                        </EmptyHeader>
                    </Empty>
                ) : (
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
                                onClick={() => loadSpecs()}
                                data-attr="inbox-space-specs-retry"
                            >
                                Try again
                            </Button>
                        </EmptyContent>
                    </Empty>
                )
            ) : specs.length === 0 ? (
                <Empty className="py-12" data-attr="inbox-space-specs-empty">
                    <EmptyHeader>
                        <EmptyMedia variant="icon">
                            <IconDocument />
                        </EmptyMedia>
                        <EmptyTitle>No specs yet</EmptyTitle>
                        <EmptyDescription>
                            Write a spec to describe something to build in this space, or accept one proposed by a
                            scout.
                        </EmptyDescription>
                    </EmptyHeader>
                    <EmptyContent>
                        <Button
                            type="button"
                            variant="primary"
                            onClick={() => openCreateDialog('empty_state')}
                            data-attr="inbox-space-specs-new-empty"
                        >
                            <IconPlus />
                            New spec
                        </Button>
                    </EmptyContent>
                </Empty>
            ) : groupedSpecs.length === 0 ? (
                viewFilter === 'needs_you' ? (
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
                                onClick={() => setViewFilter('all')}
                                data-attr="inbox-space-specs-show-all"
                            >
                                Show all specs
                            </Button>
                        </EmptyContent>
                    </Empty>
                ) : (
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
                                onClick={() => setShowDismissed(true)}
                                data-attr="inbox-space-specs-show-dismissed"
                            >
                                Show dismissed
                            </Button>
                            <Button
                                type="button"
                                variant="primary"
                                onClick={() => openCreateDialog('empty_state')}
                                data-attr="inbox-space-specs-new-empty"
                            >
                                <IconPlus />
                                New spec
                            </Button>
                        </EmptyContent>
                    </Empty>
                )
            ) : (
                <div className="flex flex-col gap-5" data-attr="inbox-space-specs-groups">
                    {groupedSpecs.map((group) => (
                        <section
                            key={group.state}
                            className="flex flex-col gap-2"
                            aria-labelledby={`space-specs-group-${group.state}`}
                            data-attr={`inbox-space-specs-group-${group.state}`}
                        >
                            <div className="flex items-center gap-2">
                                <Heading
                                    size="sm"
                                    render={<h2 id={`space-specs-group-${group.state}`} className="m-0" />}
                                >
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
                                        updating={Boolean(
                                            Object.prototype.hasOwnProperty.call(updatingSpecIds, spec.id) &&
                                            updatingSpecIds[spec.id]
                                        )}
                                        onOpen={(specId) => openSpec(specId, 'row')}
                                        onTransitionState={(specId, nextState) =>
                                            transitionSpecState(specId, nextState, 'row')
                                        }
                                        onCopyPrompt={(targetSpec) => copySpecPrompt(targetSpec, 'row')}
                                    />
                                ))}
                            </CardGroup>
                        </section>
                    ))}
                </div>
            )}

            <SpaceSpecDrawer spaceId={spaceId} />
            <CreateSpecDialog spaceId={spaceId} />
        </div>
    )
}
