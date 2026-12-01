import { useActions, useValues } from 'kea'

import { ResourceReferencesTable } from 'lib/components/ResourceReferences/ResourceReferencesTable'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'

import { SceneSection } from '~/layout/scenes/components/SceneSection'

import { DefinitionQueryCountCard } from './DefinitionQueryCountCard'
import { eventDefinitionReferencesLogic } from './eventDefinitionReferencesLogic'

export interface EventDefinitionUsageProps {
    definitionId: string
    queryCount: number | null
    queryCountLoading: boolean
    queryCountFailed: boolean
}

export function EventDefinitionUsage({
    definitionId,
    queryCount,
    queryCountLoading,
    queryCountFailed,
}: EventDefinitionUsageProps): JSX.Element {
    const logic = eventDefinitionReferencesLogic({ definitionId })
    const { referenceRows, referencesLoading, referencesFailed, search } = useValues(logic)
    const { setSearch } = useActions(logic)

    return (
        <SceneSection
            title="Usage"
            description="How often this event was queried in the last 30 days, and the insights, experiments, cohorts and other resources that use it."
        >
            <div className="flex flex-wrap gap-2">
                <DefinitionQueryCountCard
                    queryCount={queryCount}
                    loading={queryCountLoading}
                    failed={queryCountFailed}
                />
            </div>
            {referencesFailed ? (
                <LemonBanner type="error">
                    Couldn't load what uses this event. Refresh the page to try again.
                </LemonBanner>
            ) : (
                <ResourceReferencesTable
                    references={referenceRows}
                    loading={referencesLoading}
                    search={search}
                    onSearchChange={setSearch}
                    source="event_definition"
                    emptyState="Nothing uses this event yet."
                />
            )}
        </SceneSection>
    )
}
