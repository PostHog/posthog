import './PropertyDefinitionsTable.scss'

import { useActions, useValues } from 'kea'

import { LemonInput, LemonSelect, LemonTag, Link, Tooltip } from '@posthog/lemon-ui'

import { ObjectTags } from 'lib/components/ObjectTags/ObjectTags'
import { TagSelect } from 'lib/components/TagSelect'
import { TaxonomicFilterGroupType } from 'lib/components/TaxonomicFilter/types'
import { EVENT_PROPERTY_DEFINITIONS_PER_PAGE } from 'lib/constants'
import { LemonBanner } from 'lib/lemon-ui/LemonBanner'
import { LemonTable, LemonTableColumn, LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { cn } from 'lib/utils/css-classes'
import { DefinitionQueryUsageCell } from 'scenes/data-management/definition/usage/DefinitionQueryUsageCell'
import { DefinitionsSceneTabs } from 'scenes/data-management/DefinitionsSceneTabs'
import { DefinitionHeader, getPropertyDefinitionIcon } from 'scenes/data-management/events/DefinitionHeader'
import { propertyDefinitionsTableLogic } from 'scenes/data-management/properties/propertyDefinitionsTableLogic'
import { PropertyExampleValues } from 'scenes/data-management/properties/PropertyExampleValues'
import { PropertyTypeSwitch } from 'scenes/data-management/properties/PropertyTypeSwitch'
import { verifiedFilterFromOption, verifiedFilterValue, verifiedOptions } from 'scenes/data-management/utils'
import { sceneConfigurations } from 'scenes/scenes'
import { Scene } from 'scenes/sceneTypes'
import { urls } from 'scenes/urls'

import { SceneContent } from '~/layout/scenes/components/SceneContent'
import { SceneTitleSection } from '~/layout/scenes/components/SceneTitleSection'
import { PropertyDefinition } from '~/types'

export function PropertyDefinitionsTable(): JSX.Element {
    const {
        propertyDefinitions,
        propertyDefinitionsLoading,
        filters,
        propertyTypeOptions,
        showVerifiedFilter,
        showQueryUsage,
        queryUsageRequested,
    } = useValues(propertyDefinitionsTableLogic)
    const { loadPropertyDefinitions, setFilters, setPropertyType } = useActions(propertyDefinitionsTableLogic)

    const columns: LemonTableColumns<PropertyDefinition> = [
        {
            key: 'icon',
            width: 0,
            render: function Render(_, definition: PropertyDefinition) {
                return <span className="text-xl text-secondary">{getPropertyDefinitionIcon(definition)}</span>
            },
        },
        {
            title: 'Name',
            key: 'name',
            render: function Render(_, definition: PropertyDefinition) {
                return (
                    <div className="flex items-center gap-2">
                        <DefinitionHeader
                            definition={definition}
                            to={urls.propertyDefinition(definition.id)}
                            taxonomicGroupType={TaxonomicFilterGroupType.EventProperties}
                        />
                        {definition.warehouse_origin && (
                            <Tooltip
                                title={`Populated from data warehouse${
                                    definition.warehouse_origin.table_name
                                        ? ` table ${definition.warehouse_origin.table_name}`
                                        : ''
                                }${
                                    definition.warehouse_origin.last_synced_at
                                        ? ` (last synced ${definition.warehouse_origin.last_synced_at})`
                                        : ''
                                }`}
                            >
                                <LemonTag type="completion">Warehouse</LemonTag>
                            </Tooltip>
                        )}
                    </div>
                )
            },
            sorter: (a, b) => a.name.localeCompare(b.name),
        },
        {
            title: 'Type',
            key: 'type',
            render: function RenderType(_, definition: PropertyDefinition) {
                return definition.property_type ? (
                    <LemonTag type="success" className="uppercase">
                        {definition.property_type}
                    </LemonTag>
                ) : (
                    <span className="text-secondary">—</span>
                )
            },
        },
        ...(showQueryUsage
            ? [
                  {
                      title: 'Examples',
                      key: 'example_values',
                      render: function Render(_, definition: PropertyDefinition) {
                          return <PropertyExampleValues values={definition.example_values} />
                      },
                  } as LemonTableColumn<PropertyDefinition, keyof PropertyDefinition | undefined>,
                  {
                      title: 'Queries · 30d',
                      key: 'query_usage',
                      align: 'right',
                      tooltip: 'How often queries used this property in the last 30 days, including today.',
                      sorter: true,
                      render: function Render(_, definition: PropertyDefinition) {
                          return definition.virtual ? null : (
                              <DefinitionQueryUsageCell usage={definition.query_usage} loading={!queryUsageRequested} />
                          )
                      },
                  } as LemonTableColumn<PropertyDefinition, keyof PropertyDefinition | undefined>,
              ]
            : []),
        {
            title: 'Tags',
            key: 'tags',
            render: function Render(_, definition: PropertyDefinition) {
                return <ObjectTags tags={definition.tags ?? []} staticOnly />
            },
        } as LemonTableColumn<PropertyDefinition, keyof PropertyDefinition | undefined>,
    ]

    return (
        <SceneContent data-attr="manage-events-table">
            <DefinitionsSceneTabs activeKey="properties" />
            <SceneTitleSection
                name={sceneConfigurations[Scene.PropertyDefinition].name}
                description={sceneConfigurations[Scene.PropertyDefinition].description}
                resourceType={{
                    type: sceneConfigurations[Scene.PropertyDefinition].iconType || 'default_icon_type',
                }}
            />
            {!showQueryUsage && (
                <LemonBanner type="info">
                    Looking for {filters.type === 'person' ? 'person ' : ''}property usage statistics?{' '}
                    <Link
                        to={urls.insightNewHogQL({
                            query:
                                'SELECT arrayJoin(JSONExtractKeys(properties)) AS property_key, count()\n' +
                                (filters.type === 'person' ? 'FROM persons\n' : 'FROM events\n') +
                                (filters.type === 'person' ? '' : 'WHERE {filters}\n') +
                                'GROUP BY property_key\n' +
                                'ORDER BY count() DESC',
                            filters: { dateRange: { date_from: '-24h' } },
                        })}
                    >
                        Query with SQL
                    </Link>
                </LemonBanner>
            )}
            <div className={cn('flex flex-wrap justify-between items-center gap-2')}>
                <LemonInput
                    type="search"
                    placeholder="Search for properties"
                    onChange={(e) => setFilters({ property: e || '' })}
                    value={filters.property}
                    className="flex-1 min-w-60"
                />
                <div className="flex flex-wrap items-center gap-2 flex-shrink-0">
                    {showQueryUsage ? (
                        <>
                            <PropertyTypeSwitch
                                type={filters.type}
                                groupTypeIndex={filters.group_type_index}
                                options={propertyTypeOptions}
                                onSelect={setPropertyType}
                            />
                            <span>Tags:</span>
                            <TagSelect
                                defaultLabel="Any tags"
                                value={filters.tags || []}
                                onChange={(tags) => setFilters({ tags })}
                                data-attr="property-tags-filter"
                                size="small"
                            />
                        </>
                    ) : (
                        <LemonSelect
                            options={propertyTypeOptions}
                            value={`${filters.type}::${filters.group_type_index ?? ''}`}
                            onSelect={setPropertyType}
                        />
                    )}
                    {showVerifiedFilter && (
                        <>
                            <span>Status:</span>
                            <LemonSelect
                                value={verifiedFilterValue(filters.verified)}
                                options={verifiedOptions}
                                data-attr="property-verified-filter"
                                dropdownMatchSelectWidth={false}
                                onChange={(value) => {
                                    setFilters({
                                        verified: verifiedFilterFromOption(value),
                                    })
                                }}
                                size="small"
                            />
                        </>
                    )}
                </div>
            </div>
            <LemonTable
                columns={columns}
                className="event-properties-definition-table"
                data-attr="event-properties-definition-table"
                loading={propertyDefinitionsLoading}
                rowKey="id"
                pagination={{
                    controlled: true,
                    currentPage: propertyDefinitions?.page ?? 1,
                    entryCount: propertyDefinitions?.count ?? 0,
                    pageSize: EVENT_PROPERTY_DEFINITIONS_PER_PAGE,
                    onForward: propertyDefinitions.next
                        ? () => {
                              loadPropertyDefinitions(propertyDefinitions.next)
                          }
                        : undefined,
                    onBackward: propertyDefinitions.previous
                        ? () => {
                              loadPropertyDefinitions(propertyDefinitions.previous)
                          }
                        : undefined,
                }}
                dataSource={propertyDefinitions.results}
                useURLForSorting={false}
                sorting={
                    filters.ordering
                        ? { columnKey: 'query_usage', order: filters.ordering.startsWith('-') ? -1 : 1 }
                        : undefined
                }
                onSort={(newSorting) =>
                    setFilters({
                        ordering:
                            newSorting?.columnKey === 'query_usage'
                                ? `${newSorting.order === -1 ? '-' : ''}query_usage`
                                : undefined,
                    })
                }
                emptyState="No property definitions"
                nouns={['property', 'properties']}
            />
        </SceneContent>
    )
}
