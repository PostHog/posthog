import { useActions, useValues } from 'kea'

import { ObjectTags } from 'lib/components/ObjectTags/ObjectTags'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { TZLabel } from 'lib/components/TZLabel'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonTable, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { DefinitionHeader } from 'scenes/data-management/events/DefinitionHeader'
import { urls } from 'scenes/urls'

import { SceneSection } from '~/layout/scenes/components/SceneSection'
import { EventDefinition } from '~/types'

import { TOP_EVENTS_PER_PAGE, propertyTopEventsLogic } from './propertyTopEventsLogic'

export function PropertyDefinitionTopEvents({ propertyName }: { propertyName: string }): JSX.Element {
    const logic = propertyTopEventsLogic({ propertyName })
    const { topEvents, topEventsLoading, topEventsFailed, page } = useValues(logic)
    const { setPage, loadTopEvents } = useActions(logic)
    const count = topEvents?.count ?? 0

    const columns: LemonTableColumns<EventDefinition> = [
        {
            title: 'Event',
            key: 'event',
            render: function Render(_, definition: EventDefinition) {
                return (
                    <DefinitionHeader
                        definition={definition}
                        to={urls.eventDefinition(definition.id)}
                        taxonomicGroupType={TaxonomicFilterGroupType.Events}
                    />
                )
            },
        },
        {
            title: 'Tags',
            key: 'tags',
            render: function Render(_, definition: EventDefinition) {
                return <ObjectTags tags={definition.tags ?? []} staticOnly />
            },
        },
        {
            title: 'Last seen',
            key: 'last_seen_at',
            align: 'right',
            render: function Render(_, definition: EventDefinition) {
                return definition.last_seen_at ? <TZLabel time={definition.last_seen_at} /> : <span>-</span>
            },
        },
    ]

    return (
        <SceneSection
            title="Top events"
            description="Events that have been sent with this property, most recently seen first."
        >
            {topEventsFailed ? (
                <LemonBanner
                    type="error"
                    action={{
                        children: 'Try again',
                        onClick: () => loadTopEvents(),
                        'data-attr': 'property-top-events-retry',
                    }}
                >
                    Couldn't load the events sent with this property.
                </LemonBanner>
            ) : (
                <LemonTable
                    data-attr="property-definition-top-events"
                    columns={columns}
                    // DefinitionHeader takes the handwritten EventDefinition type, and the generated list type carries its fields.
                    dataSource={(topEvents?.results ?? []) as unknown as EventDefinition[]}
                    loading={topEventsLoading}
                    emptyState="No events have been sent with this property yet"
                    nouns={['event', 'events']}
                    pagination={{
                        controlled: true,
                        pageSize: TOP_EVENTS_PER_PAGE,
                        currentPage: page,
                        entryCount: count,
                        onForward: page * TOP_EVENTS_PER_PAGE < count ? () => setPage(page + 1) : undefined,
                        onBackward: page > 1 ? () => setPage(page - 1) : undefined,
                    }}
                />
            )}
        </SceneSection>
    )
}
