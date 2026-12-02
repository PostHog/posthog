import { useActions, useValues } from 'kea'

import { ResourceReferencesTable } from 'lib/components/ResourceReferences/ResourceReferencesTable'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'

import { SceneSection } from '~/layout/scenes/components/SceneSection'

import { eventDefinitionReferencesLogic } from './eventDefinitionReferencesLogic'

export interface EventDefinitionReferencesProps {
    definitionId: string
}

export function EventDefinitionReferences({ definitionId }: EventDefinitionReferencesProps): JSX.Element {
    const logic = eventDefinitionReferencesLogic({ definitionId })
    const { referenceRows, referencesCapped, referencesLoading, referencesFailed, search } = useValues(logic)
    const { setSearch } = useActions(logic)

    return (
        <SceneSection
            title="Used in"
            description="The insights, experiments, cohorts and other resources that use this event, directly or through an action."
        >
            {referencesFailed ? (
                <LemonBanner type="error">
                    Couldn't load what uses this event. Refresh the page to try again.
                </LemonBanner>
            ) : (
                <ResourceReferencesTable
                    references={referenceRows}
                    capped={referencesCapped}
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
