import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    DropdownMenu,
    DropdownMenuCheckboxItem,
    DropdownMenuContent,
    FilterClearItem,
    FilterMenuTrigger,
    ToggleGroup,
    ToggleGroupItem,
} from '@posthog/quill'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import type { SpaceId } from '../spaceTypes'
import { CreateSpecDialog } from './CreateSpecDialog'
import { SpaceSpecDrawer } from './SpaceSpecDrawer'
import { SpaceSpecsBody } from './SpaceSpecsBody'
import { spaceSpecsLogic } from './spaceSpecsLogic'
import type { SpaceSpecViewFilter } from './specUtils'

export interface SpaceSpecsTabProps {
    spaceId: SpaceId
}

function specsRefreshErrorMessage(specsForbidden: boolean, specsErrorStatus: number | null): string {
    if (specsForbidden) {
        return 'You don’t have access to refresh specs in this space.'
    }
    if (specsErrorStatus === 404) {
        return 'Space not found. This space may have been deleted or belongs to another project.'
    }
    return 'Couldn’t refresh specs. Check your connection and try again.'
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

    const canRetryRefresh = !specsForbidden && specsErrorStatus !== 404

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
                            {specsRefreshErrorMessage(specsForbidden, specsErrorStatus)}
                        </CalloutDescription>
                    </CalloutContent>
                    {canRetryRefresh && (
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

            <SpaceSpecsBody
                specsCount={specs.length}
                specsLoaded={specsLoaded}
                specsLoading={specsLoading}
                specsResponseLoading={specsResponseLoading}
                specsUnavailable={specsUnavailable}
                specsForbidden={specsForbidden}
                specsErrorStatus={specsErrorStatus}
                groupedSpecs={groupedSpecs}
                viewFilter={viewFilter}
                updatingSpecIds={updatingSpecIds}
                onRetry={() => loadSpecs()}
                onShowAll={() => setViewFilter('all')}
                onShowDismissed={() => setShowDismissed(true)}
                onOpenCreate={() => openCreateDialog('empty_state')}
                onOpenSpec={(specId) => openSpec(specId, 'row')}
                onTransitionState={(specId, nextState) => transitionSpecState(specId, nextState, 'row')}
                onCopyPrompt={(targetSpec) => copySpecPrompt(targetSpec, 'row')}
            />

            <SpaceSpecDrawer spaceId={spaceId} />
            <CreateSpecDialog spaceId={spaceId} />
        </div>
    )
}
