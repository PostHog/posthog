import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useMemo } from 'react'

import { IconBadge, IconEye, IconHide, IconInfo } from '@posthog/icons'
import { LemonTag, LemonTagType, Link, Spinner, Tooltip } from '@posthog/lemon-ui'
import { Button } from '@posthog/quill'

import { FlaggedFeature } from 'lib/components/FlaggedFeature'
import { ImageCarousel } from 'lib/components/ImageCarousel/ImageCarousel'
import { NotFound } from 'lib/components/NotFound'
import { ObjectTags } from 'lib/components/ObjectTags/ObjectTags'
import { PropertyKeyInfo } from 'lib/components/PropertyKeyInfo'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { TZLabel } from 'lib/components/TZLabel'
import { UserActivityIndicator } from 'lib/components/UserActivityIndicator/UserActivityIndicator'
import ViewRecordingsPlaylistButton from 'lib/components/ViewRecordingButton/ViewRecordingsPlaylistButton'
import { FEATURE_FLAGS } from 'lib/constants'
import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonButton } from 'lib/lemon-ui/LemonButton'
import { LemonDialog } from 'lib/lemon-ui/LemonDialog'
import { LemonField } from 'lib/lemon-ui/LemonField'
import { LemonRadio } from 'lib/lemon-ui/LemonRadio'
import { ProfilePicture } from 'lib/lemon-ui/ProfilePicture'
import { SpinnerOverlay } from 'lib/lemon-ui/Spinner/Spinner'
import { getPrimaryPropertyForEvent } from 'lib/utils/events'
import {
    DefinitionLogicProps,
    decodeDefinitionId,
    definitionLogic,
} from 'scenes/data-management/definition/definitionLogic'
import { EventDefinitionExperiments } from 'scenes/data-management/events/EventDefinitionExperiments'
import { EventDefinitionInsights } from 'scenes/data-management/events/EventDefinitionInsights'
import { EventDefinitionProperties } from 'scenes/data-management/events/EventDefinitionProperties'
import { EventDefinitionSchema } from 'scenes/data-management/events/EventDefinitionSchema'
import { LinkedHogFunctions } from 'scenes/hog-functions/list/LinkedHogFunctions'
import { SceneExport } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import type { EnterprisePropertyDefinitionApi } from '~/generated/core/api.schemas'
import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneDivider } from '~/layout/scenes/components/SceneDivider'
import { SceneSection } from '~/layout/scenes/components/SceneSection'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { defaultDataTableColumns } from '~/queries/nodes/DataTable/utils'
import { Query } from '~/queries/Query/Query'
import { NodeKind } from '~/queries/schema/schema-general'
import { getCoreFilterDefinition, getFilterLabel, getVirtualPropertyDefinition } from '~/taxonomy/helpers'
import {
    EventDefinition,
    FilterLogicalOperator,
    PropertyDefinition,
    PropertyDefinitionType,
    PropertyDefinitionVerificationStatus,
} from '~/types'

import { getEventDefinitionIcon, getPropertyDefinitionIcon } from '../events/DefinitionHeader'
import { PropertyDefinitionTopEvents } from './PropertyDefinitionTopEvents'
import { DefinitionUsageSection } from './usage/DefinitionUsageSection'
import { PropertyDefinitionUsage } from './usage/PropertyDefinitionUsage'
import { propertyUsageEntry } from './usage/propertyUsageEntry'

// pinned: mirrors SKIP_EVENT_PROPERTY_PREFIXES in rust/property-defs-rs/src/types.rs
const EVENT_PROPERTY_UNTRACKED_PREFIXES = ['$feature/', '$feature_enrollment/']
const DEFINITIONS_DOCS_URL = 'https://posthog.com/docs/data/events#managing-event-definitions'

export const scene: SceneExport<DefinitionLogicProps> = {
    component: DefinitionView,
    logic: definitionLogic,
    paramsToProps: ({ params: { id } }) => ({ id: decodeDefinitionId(id) }),
}

type StatusProps = {
    tagType: LemonTagType
    label: string
    icon: React.ReactNode
    tooltip: string
}

const getStatusProps = (isProperty: boolean): Record<PropertyDefinitionVerificationStatus, StatusProps> => ({
    verified: {
        tagType: 'success',
        label: 'Verified',
        icon: <IconBadge />,
        tooltip: `This ${
            isProperty ? 'property' : 'event'
        } is verified and can be used in filters and other selection components.`,
    },
    hidden: {
        tagType: 'danger',
        label: 'Hidden',
        icon: <IconHide />,
        tooltip: `This ${
            isProperty ? 'property' : 'event'
        } is hidden and will not appear in filters and other selection components.`,
    },
    visible: {
        tagType: 'default',
        label: 'Visible',
        icon: <IconEye />,
        tooltip: `This ${
            isProperty ? 'property' : 'event'
        } is visible and can be used in filters and other selection components.`,
    },
})

function PrimaryPropertyDetail({ definition }: { definition: EventDefinition }): JSX.Element {
    const taxonomyPrimary = getPrimaryPropertyForEvent(definition.name)
    const teamOverride = definition.primary_property
    const effective = taxonomyPrimary ?? teamOverride
    const isBuiltIn = !!taxonomyPrimary

    return (
        <div className="flex flex-col flex-1 basis-48 min-w-48">
            <h5>Primary property</h5>
            <b>
                {effective ? (
                    <span className="flex items-center gap-1">
                        <PropertyKeyInfo
                            value={effective}
                            type={TaxonomicFilterGroupType.EventProperties}
                            disableIcon
                        />
                        {isBuiltIn && (
                            <Tooltip title="This is a built-in default for this event. Team overrides are not applied to events with a built-in primary property.">
                                <LemonTag type="muted" size="small">
                                    Built-in
                                </LemonTag>
                            </Tooltip>
                        )}
                    </span>
                ) : (
                    '-'
                )}
            </b>
            <p className="italic text-secondary text-xs mt-1 mb-0">
                If set, this property's value is shown alongside the event name in surfaces like the session replay
                inspector.
            </p>
        </div>
    )
}

export function DefinitionView(rawProps: DefinitionLogicProps): JSX.Element {
    // The app renders scene components with raw route params, so decode the id like paramsToProps does
    const props = { ...rawProps, id: decodeDefinitionId(rawProps.id) }
    const logic = definitionLogic(props)
    const {
        definition,
        definitionLoading,
        definitionMissing,
        singular,
        isEvent,
        isProperty,
        metrics,
        metricsLoading,
        metricsFailed,
    } = useValues(logic)
    const { deleteDefinition, stopIngestingEvent } = useActions(logic)
    const todayRailNav = useFeatureFlag('TODAY_RAIL_NAV')
    const showUsageSection = useFeatureFlag('DEFINITION_USAGE_SECTION')

    const memoizedQuery = useMemo(() => {
        const columnsToUse =
            'default_columns' in definition && !!definition.default_columns?.length
                ? definition.default_columns
                : defaultDataTableColumns(NodeKind.EventsQuery)

        return {
            kind: NodeKind.DataTableNode,
            source: {
                kind: NodeKind.EventsQuery,
                select: columnsToUse,
                event: definition.name,
                after: '-24h',
            },
            full: true,
            showEventFilter: false,
            showPersistentColumnConfigurator: true,
            context: {
                type: 'event_definition',
                eventDefinitionId: definition.id,
            },
        }
    }, [definition])

    if (definitionLoading) {
        return <SpinnerOverlay sceneLevel />
    }

    if (definitionMissing) {
        return <NotFound object={singular} />
    }

    const definitionStatus = definition.verified ? 'verified' : definition.hidden ? 'hidden' : 'visible'

    const statusProps = getStatusProps(isProperty)

    const isVirtual = 'virtual' in definition && !!definition.virtual
    const usageEntry =
        showUsageSection && isProperty
            ? propertyUsageEntry(
                  definition as PropertyDefinition & Pick<EnterprisePropertyDefinitionApi, 'group_type_index'>
              )
            : null
    // Resolve label and description from the same taxonomy group the definition came from, so they can't disagree
    const virtualProperty = isVirtual ? getVirtualPropertyDefinition(definition.id) : null
    const propertyLabelGroup = virtualProperty?.group ?? TaxonomicFilterGroupType.EventProperties
    const formattedName = getFilterLabel(
        definition.name,
        isEvent ? TaxonomicFilterGroupType.Events : propertyLabelGroup
    )
    // Taxonomy descriptions can be rich (links, code), so render them directly for virtual definitions
    const description = virtualProperty
        ? getCoreFilterDefinition(definition.name, virtualProperty.group)?.description
        : definition.description

    const openEditDefinition = (): void => {
        if (isProperty) {
            router.actions.push(urls.propertyDefinitionEdit(definition.id))
        } else {
            router.actions.push(urls.eventDefinitionEdit(definition.id))
        }
    }

    // `hidden` is only on the enterprise definition, which the drop also needs. Dropping a PostHog
    // event such as $pageview breaks other products, so the API refuses those too.
    const canStopIngesting = isEvent && 'hidden' in definition && !definition.name.startsWith('$')

    const recreatedNote = `The definition will be re-created if the ${singular} is seen again.`

    const openDeleteDialog = (): void =>
        LemonDialog.openForm({
            title: `Delete ${singular} definition ${formattedName}?`,
            description: (
                <>
                    <p>
                        The {singular} definition will disappear from selectors. Existing event data will not be
                        deleted, see <Link to={DEFINITIONS_DOCS_URL}>docs</Link>.
                    </p>
                    {!canStopIngesting && <p>{recreatedNote}</p>}
                </>
            ),
            initialValues: { deleteMode: 'definition_only' },
            content: canStopIngesting ? (
                <LemonField name="deleteMode">
                    {({ value, onChange }) => (
                        <LemonRadio
                            value={value}
                            onChange={onChange}
                            options={[
                                {
                                    value: 'definition_only',
                                    label: 'Delete definition only',
                                    description: recreatedNote,
                                },
                                {
                                    value: 'stop_ingesting',
                                    label: 'Delete and stop ingesting',
                                    description:
                                        "New events are dropped before they enter the database and can't be recovered.",
                                    'data-attr': 'event-definition-delete-stop-ingesting',
                                },
                            ]}
                        />
                    )}
                </LemonField>
            ) : undefined,
            getPrimaryButtonProps: ({ deleteMode }) => ({
                status: 'danger',
                children: deleteMode === 'stop_ingesting' ? 'Delete and drop events' : 'Delete definition',
            }),
            onSubmit: ({ deleteMode }) => (deleteMode === 'stop_ingesting' ? stopIngestingEvent() : deleteDefinition()),
            width: 448,
        })

    return (
        <SceneContent>
            <SceneTitleSection
                name={formattedName}
                resourceType={
                    isEvent
                        ? {
                              type: 'event definition',
                              forceIcon: getEventDefinitionIcon(definition),
                          }
                        : {
                              type: 'property definition',
                              forceIcon: getPropertyDefinitionIcon(definition),
                          }
                }
                actions={
                    <>
                        {isEvent && (
                            <ViewRecordingsPlaylistButton
                                filters={{
                                    filter_group: {
                                        type: FilterLogicalOperator.And,
                                        values: [
                                            {
                                                type: FilterLogicalOperator.And,
                                                values: [
                                                    {
                                                        id: definition.name,
                                                        type: 'events',
                                                        order: 0,
                                                        name: definition.name,
                                                    },
                                                ],
                                            },
                                        ],
                                    },
                                }}
                                type="secondary"
                                size="small"
                                data-attr="event-definition-view-recordings"
                            />
                        )}
                        {!isVirtual &&
                            (todayRailNav ? (
                                <>
                                    <Button
                                        data-attr="delete-definition"
                                        variant="destructive-outline"
                                        onClick={openDeleteDialog}
                                        tooltip="Delete this definition. Associated data will remain."
                                    >
                                        Delete
                                    </Button>
                                    <Button data-attr="edit-definition" variant="outline" onClick={openEditDefinition}>
                                        Edit
                                    </Button>
                                </>
                            ) : (
                                <>
                                    <LemonButton
                                        data-attr="delete-definition"
                                        type="secondary"
                                        status="danger"
                                        size="small"
                                        onClick={openDeleteDialog}
                                        tooltip="Delete this definition. Associated data will remain."
                                    >
                                        Delete
                                    </LemonButton>
                                    <LemonButton
                                        data-attr="edit-definition"
                                        type="secondary"
                                        size="small"
                                        onClick={openEditDefinition}
                                    >
                                        Edit
                                    </LemonButton>
                                </>
                            ))}
                    </>
                }
                forceBackTo={
                    isEvent
                        ? {
                              path: urls.eventDefinitions(),
                              name: 'Event definitions',
                              key: 'events',
                          }
                        : {
                              path: urls.propertyDefinitions(),
                              name: 'Property definitions',
                              key: 'properties',
                          }
                }
            />

            {'scheduled_deletion_at' in definition && definition.scheduled_deletion_at && (
                <LemonBanner type="warning">
                    Ingestion of this event was stopped, so its definition will be deleted after{' '}
                    <TZLabel time={definition.scheduled_deletion_at} timestampStyle="absolute" formatTime="h:mm A" />.
                    To cancel the delete, edit the event and set its status to Visible or Verified. To ingest the event
                    again, remove its condition from the <Link to={urls.eventFiltering()}>event ingestion filter</Link>.
                </LemonBanner>
            )}

            <div className="deprecated-space-y-2">
                {formattedName !== definition.name && (
                    <div className="flex flex-wrap items-center gap-2 text-secondary">
                        <div>{isProperty ? 'Property' : 'Event'} name:</div>
                        <LemonTag className="font-mono">{definition.name}</LemonTag>
                    </div>
                )}
                <h5>Description</h5>
                <div className="definition-description my-2" data-attr="definition-description-view">
                    {description ||
                        (isVirtual ? (
                            <span className="text-muted italic">No description</span>
                        ) : (
                            <span className="text-muted italic">Add a description for this {singular}</span>
                        ))}
                </div>
                {definition.tags && definition.tags.length > 0 && (
                    <ObjectTags
                        tags={definition.tags}
                        data-attr="definition-tags-view"
                        className="definition-tags"
                        saving={definitionLoading}
                    />
                )}

                {!!(definition as EventDefinition).media_preview_urls?.length && (
                    <div className="mt-4">
                        <h5 className="mb-2">
                            Preview{' '}
                            <Tooltip title="Previews show where a client side event is triggered. Upload a screenshot or design.">
                                <IconInfo className="text-sm" />
                            </Tooltip>
                        </h5>
                        <ImageCarousel imageUrls={(definition as EventDefinition).media_preview_urls!} />
                    </div>
                )}
                <UserActivityIndicator at={definition.updated_at} by={definition.updated_by} />
            </div>

            <SceneDivider />

            <div className="flex flex-wrap gap-4">
                {isEvent && (
                    <div className="flex flex-col flex-1 basis-48 min-w-48">
                        <h5>
                            First seen{' '}
                            <Tooltip title="This is the first time this event was ingested. Event timestamps can be historical, so it may not match the timestamp of the earliest event.">
                                <IconInfo className="text-sm" />
                            </Tooltip>
                        </h5>
                        <b>{definition.created_at ? <TZLabel time={definition.created_at} /> : '-'}</b>
                    </div>
                )}
                {isEvent && (
                    <div className="flex flex-col flex-1 basis-48 min-w-48">
                        <h5>
                            Last seen{' '}
                            <Tooltip title="This is the last time this event was ingested. Event timestamps can be historical, so it may not match the timestamp of the latest event.">
                                <IconInfo className="text-sm" />
                            </Tooltip>
                        </h5>
                        <b>{definition.last_seen_at ? <TZLabel time={definition.last_seen_at} /> : '-'}</b>
                    </div>
                )}
                {isEvent && !showUsageSection && (
                    <div className="flex flex-col flex-1 basis-48 min-w-48">
                        <h5>
                            30 day queries{' '}
                            <Tooltip title="Number of times this event has been queried in the last 30 days">
                                <IconInfo className="text-sm" />
                            </Tooltip>
                        </h5>
                        <b>
                            {metricsLoading ? (
                                <Spinner textColored />
                            ) : (
                                <>{metrics?.query_usage_30_day ? metrics.query_usage_30_day.toLocaleString() : '-'}</>
                            )}
                        </b>
                    </div>
                )}
                {'owner' in definition && (
                    <div className="flex flex-col flex-1 basis-48 min-w-48" data-attr="definition-owner-view">
                        <h5>Owner</h5>
                        <b>
                            {definition.owner ? (
                                <ProfilePicture user={definition.owner} size="md" showName />
                            ) : (
                                <span className="text-secondary italic">No owner</span>
                            )}
                        </b>
                    </div>
                )}

                {definitionStatus && (
                    <div className="flex flex-col flex-1 basis-48 min-w-48">
                        <h5>Verification status</h5>
                        <div>
                            <LemonTag type={statusProps[definitionStatus].tagType}>
                                {statusProps[definitionStatus].icon}
                                {statusProps[definitionStatus].label}
                            </LemonTag>
                        </div>
                        <p className="italic text-secondary text-xs mt-1 mb-0">
                            {statusProps[definitionStatus].tooltip}
                        </p>
                    </div>
                )}

                {isVirtual && (
                    <div className="flex flex-col flex-1 basis-48 min-w-48">
                        <h5>Source</h5>
                        <div>
                            <LemonTag type="highlight">Virtual</LemonTag>
                        </div>
                        <p className="italic text-secondary text-xs mt-1 mb-0">
                            This property is computed at query time rather than stored, so it can't be edited or
                            deleted.
                        </p>
                    </div>
                )}

                {isProperty && (
                    <div className="flex flex-col flex-1 basis-48 min-w-48">
                        <h5>Property type</h5>
                        <b>{(definition as PropertyDefinition).property_type ?? '-'}</b>
                    </div>
                )}

                {isEvent && <PrimaryPropertyDetail definition={definition as EventDefinition} />}
            </div>

            <SceneDivider />

            {usageEntry && <PropertyDefinitionUsage entry={usageEntry} />}

            {isProperty &&
                showUsageSection &&
                !isVirtual &&
                definition.id !== 'new' &&
                (definition as PropertyDefinition).type === PropertyDefinitionType.Event &&
                // Ingestion doesn't record which events carry these properties, so the list would always be empty.
                !EVENT_PROPERTY_UNTRACKED_PREFIXES.some((prefix) => definition.name.startsWith(prefix)) && (
                    <>
                        <PropertyDefinitionTopEvents propertyName={definition.name} />
                        <SceneDivider />
                    </>
                )}

            {isEvent && definition.id !== 'new' && (
                <>
                    <FlaggedFeature flag={FEATURE_FLAGS.SCHEMA_MANAGEMENT}>
                        <EventDefinitionSchema definition={definition} />
                        <SceneDivider />
                    </FlaggedFeature>
                    <EventDefinitionProperties definition={definition} />
                    <SceneDivider />
                    {showUsageSection ? (
                        <DefinitionUsageSection
                            queryCount={metrics?.query_usage_30_day ?? null}
                            queryCountLoading={metricsLoading}
                            queryCountFailed={metricsFailed}
                            insightsLogicProps={{ definitionType: 'event', name: definition.name }}
                        />
                    ) : (
                        <EventDefinitionInsights definition={definition} />
                    )}
                    <SceneDivider />
                    <EventDefinitionExperiments definition={definition} />
                    <SceneDivider />
                    <SceneSection
                        title="Connected destinations"
                        description="Get notified via Slack, webhooks or more whenever this event is captured."
                    >
                        <LinkedHogFunctions
                            type="destination"
                            forceFilterGroups={[
                                {
                                    events: [
                                        {
                                            id: `${definition.name}`,
                                            type: 'events',
                                        },
                                    ],
                                },
                            ]}
                        />
                    </SceneSection>

                    <SceneDivider />
                    <SceneSection
                        title="Matching events"
                        description="This is the list of recent events that match this definition."
                    >
                        <Query query={memoizedQuery} />
                    </SceneSection>
                </>
            )}
        </SceneContent>
    )
}
