import { useActions, useValues } from 'kea'

import { IconPlus } from '@posthog/icons'
import {
    Button,
    CardGroup,
    Empty,
    EmptyContent,
    EmptyDescription,
    EmptyHeader,
    EmptyTitle,
    Skeleton,
    Text,
} from '@posthog/quill'

import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { urls } from 'scenes/urls'

import { useSelfDrivingSpacesEnabled } from '../selfDrivingSpaces'
import type { SpaceId } from '../spaceTypes'
import { AddScoutDialog } from './AddScoutDialog'
import { DetachScoutDialog } from './DetachScoutDialog'
import { SpaceScoutRow } from './SpaceScoutRow'
import { captureSpaceScoutsSourcesLinkClicked } from './spaceScoutsAnalytics'
import { spaceScoutsLogic } from './spaceScoutsLogic'
import { resolveSpaceScoutsTabState } from './spaceScoutsUtils'

export interface SpaceScoutsTabProps {
    spaceId: SpaceId
}

export function SpaceScoutsTab({ spaceId }: SpaceScoutsTabProps): JSX.Element | null {
    const spacesEnabled = useSelfDrivingSpacesEnabled()
    const logic = spaceScoutsLogic({ spaceId })
    const {
        scouts,
        sortedScouts,
        scoutsLoading,
        scoutsResolving,
        scoutsStale,
        scoutsUnavailable,
        rollups,
        runHistoryState,
        latestRunsFailed,
    } = useValues(logic)
    const { loadScouts, openAddDialog, requestDetachScout } = useActions(logic)

    if (!spacesEnabled) {
        return null
    }

    const tabState = resolveSpaceScoutsTabState({
        scouts,
        sortedScoutsCount: sortedScouts.length,
        scoutsLoading,
        scoutsResolving,
        scoutsStale,
        scoutsUnavailable,
    })

    const sourcesNote = (
        <Text size="xs" variant="muted" render={<p className="m-0" />} data-attr="inbox-space-scouts-sources-note">
            Sources are shared by the whole project.{' '}
            <Button
                variant="link"
                size="inline"
                nativeButton={false}
                render={
                    <LinkPrimitive
                        to={urls.inbox('sources')}
                        onClick={() => captureSpaceScoutsSourcesLinkClicked(spaceId)}
                    />
                }
                data-attr="inbox-space-scouts-sources-link"
            >
                Manage sources
            </Button>
        </Text>
    )

    const renderBody = (): JSX.Element => {
        switch (tabState) {
            case 'loading':
                return (
                    <div className="flex flex-col gap-2" aria-busy="true" aria-label="Loading scouts">
                        {[0, 1, 2].map((index) => (
                            <Skeleton key={index} className="h-16 w-full rounded-md" />
                        ))}
                    </div>
                )
            case 'error':
                return (
                    <Empty className="py-10" data-attr="inbox-space-scouts-error">
                        <EmptyHeader>
                            <EmptyTitle>
                                {scouts === null ? 'Scouts didn’t load' : 'Couldn’t refresh scouts'}
                            </EmptyTitle>
                            <EmptyDescription>
                                {scouts === null
                                    ? 'Check your connection and try again.'
                                    : 'This list may be out of date. Check your connection and try again.'}
                            </EmptyDescription>
                        </EmptyHeader>
                        <EmptyContent>
                            <Button
                                type="button"
                                variant="outline"
                                loading={scoutsLoading}
                                onClick={() => loadScouts()}
                                data-attr="inbox-space-scouts-retry"
                            >
                                Try again
                            </Button>
                        </EmptyContent>
                    </Empty>
                )
            case 'empty':
                return (
                    <div className="flex flex-col gap-4">
                        <Empty className="py-10" data-attr="inbox-space-scouts-empty">
                            <EmptyHeader>
                                <EmptyTitle>No scouts in this space yet</EmptyTitle>
                                <EmptyDescription>
                                    Add a scout so it reads this space’s description, goals, and context, and files its
                                    reports here.
                                </EmptyDescription>
                            </EmptyHeader>
                            <EmptyContent>
                                <Button
                                    type="button"
                                    variant="primary"
                                    onClick={() => openAddDialog()}
                                    data-attr="inbox-space-scouts-add-empty"
                                >
                                    <IconPlus />
                                    Add scout
                                </Button>
                            </EmptyContent>
                        </Empty>
                        {sourcesNote}
                    </div>
                )
            case 'list':
                return (
                    <section className="flex flex-col gap-3" aria-label="Scouts in this space">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                            <Text size="xs" variant="muted" render={<p className="m-0 tabular-nums" />}>
                                <span>{sortedScouts.length}</span>{' '}
                                <span>{sortedScouts.length === 1 ? 'scout' : 'scouts'}</span>
                            </Text>
                            <Button
                                type="button"
                                variant="primary"
                                onClick={() => openAddDialog()}
                                data-attr="inbox-space-scouts-add"
                            >
                                <IconPlus />
                                Add scout
                            </Button>
                        </div>
                        <CardGroup>
                            {sortedScouts.map((scout) => (
                                <SpaceScoutRow
                                    key={scout.id}
                                    scout={scout}
                                    rollup={rollups.get(scout.skill_name)}
                                    runHistoryState={runHistoryState}
                                    runHistoryFailed={latestRunsFailed}
                                    onRequestDetach={requestDetachScout}
                                />
                            ))}
                        </CardGroup>
                        {sourcesNote}
                    </section>
                )
        }
    }

    return (
        <div className="flex flex-col gap-4" data-attr="inbox-space-scouts-tab" data-space-id={spaceId}>
            {renderBody()}
            <AddScoutDialog spaceId={spaceId} />
            <DetachScoutDialog spaceId={spaceId} />
        </div>
    )
}
