import {
    MakeLogicType,
    actions,
    afterMount,
    beforeUnmount,
    connect,
    kea,
    listeners,
    path,
    reducers,
    selectors,
} from 'kea'
import { loaders } from 'kea-loaders'
import { actionToUrl, router } from 'kea-router'
import posthog from 'posthog-js'

import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { buildTeamScopedPersistenceConfig } from 'lib/logic/persistence'
import { getDefaultInterval, isValidRelativeOrAbsoluteDate, updateDatesWithInterval } from 'lib/utils/dateFilters'
import { uuid } from 'lib/utils/dom'
import { objectsEqual } from 'lib/utils/objects'
import { databaseTableListLogic } from 'scenes/data-management/database/databaseTableListLogic'
import { teamLogic } from 'scenes/teamLogic'
import { urls } from 'scenes/urls'
import { MARKETING_ANALYTICS_DATA_COLLECTION_NODE_ID } from 'scenes/web-analytics/tabs/marketing-analytics/frontend/logic/marketingAnalyticsTilesLogic'

import { dataNodeCollectionLogic } from '~/queries/nodes/DataNode/dataNodeCollectionLogic'
import {
    CompareFilter,
    ConversionGoalFilter,
    CurrencyCode,
    DataWarehouseNode,
    DatabaseSchemaDataWarehouseTable,
    DatabaseSchemaQueryResponse,
    DateRange,
    IntegrationFilter,
    MarketingAnalyticsAggregatedQuery,
    MarketingAnalyticsColumnsSchemaNames,
    MarketingAnalyticsDrillDownLevel,
    MarketingAnalyticsRecommendationLevel,
    MarketingAnalyticsRecommendationResolutionState,
    MarketingAnalyticsRecommendationRule,
    MarketingAnalyticsRecommendationsConversionSourceKind,
    MarketingAnalyticsRecommendationsDataGapKind,
    NativeMarketingSource,
    NodeKind,
    ProductIntentContext,
    ProductKey,
    SourceMap,
    VALID_NATIVE_MARKETING_SOURCES,
} from '~/queries/schema/schema-general'
import { MARKETING_ANALYTICS_SCHEMA } from '~/queries/schema/schema-general'
import { DataWarehouseSettingsTab, ExternalDataSchemaStatus, ExternalDataSource, IntervalType } from '~/types'
import { ChartDisplayType } from '~/types'

import { mapUrlToProvider } from 'products/data_warehouse/frontend/shared/components/SourceIcon'
import { sourceManagementLogic } from 'products/data_warehouse/frontend/shared/logics/sourceManagementLogic'
import { marketingAnalyticsSourceValidationRetrieve } from 'products/marketing_analytics/frontend/generated/api'
import type { SourceValidationApi } from 'products/marketing_analytics/frontend/generated/api.schemas'
import type { SourceValidationApiErrorsBySource } from 'products/marketing_analytics/frontend/generated/api.schemas'

import type { PaginatedResponse } from '../../../../../../lib/api'
import type { FeatureFlagsSet } from '../../../../../../lib/logic/featureFlagLogic'
import type { ProductIntentProperties } from '../../../../../../lib/utils/product-intents'
import { validateConversionGoals } from '../components/MarketingAnalyticsValidationWarningBanner'
import { defaultConversionGoalFilter } from '../components/settings/constants'
import { SetupEntryPoint, marketingAnalyticsSettingsLogic } from './marketingAnalyticsSettingsLogic'
import { externalAdsCostTile } from './marketingCostTile'
import {
    MarketingDashboardMapper,
    NATIVE_SOURCE_HIERARCHY_SCHEMA_NAMES,
    NEEDED_FIELDS_FOR_NATIVE_MARKETING_ANALYTICS,
    findSchemaByFieldName,
    generateUniqueName,
    getEnabledNativeMarketingSources,
    getSourceMapId,
    nativeSourceDisplayLabel,
    sanitizeIntegrationFilter,
    validColumnsForTiles,
} from './utils'

/** Per-source AD_GROUP / AD sync status — drives the empty-state banner. */
export type NativeSourceHierarchyStatus = {
    sourceId: string
    sourceType: NativeMarketingSource
    supportsAdGroup: boolean
    supportsAd: boolean
    /** Not-yet-synced schemas needed for the level; empty when `*Unsupported`. */
    missingForAdGroup: string[]
    missingForAd: string[]
    /** Level can't be reached by syncing more — the data import pipeline itself
     * doesn't declare the schemas yet (e.g. LinkedIn creatives at AD). */
    adGroupUnsupported: boolean
    adUnsupported: boolean
}

export enum MarketingAnalyticsTab {
    DASHBOARD = 'dashboard',
    SEARCH_PERFORMANCE = 'search-performance',
    ATTRIBUTION = 'attribution',
    RETENTION = 'retention',
    // Still the tab key when Setup's flag is off, which is everywhere until it rolls
    // out. Removing it would change the URL and the header copy for every user of the
    // audit — which is fully rolled out — for no gain.
    INTEGRATION_HEALTH = 'integration-health',
    SETUP = 'setup',
}

/** Section within the Setup tab, synced to `?section=`. Declared here rather than
 * alongside the components so the logic doesn't import from the scene, which imports
 * the logic back. */
export enum SetupSection {
    SUGGESTIONS = 'suggestions',
    SOURCES = 'sources',
    CONVERSION_GOALS = 'conversion-goals',
    UTM_MAPPING = 'utm-mapping',
    INTEGRATION_HEALTH = 'integration-health',
    ATTRIBUTION = 'attribution',
    GENERAL = 'general',
}

export const DEFAULT_SETUP_SECTION = SetupSection.SUGGESTIONS

export interface DashboardGoalsConfigured {
    customerGoal: boolean
    revenueGoal: boolean
}

export type RecommendationsShownState =
    | 'recommendations'
    | 'empty'
    | 'error'
    | 'no_selected_source'
    | 'no_connected_source'

export interface RecommendationsShownProperties {
    state: RecommendationsShownState
    recommendation_count: number
    rule_count: number
    rules: MarketingAnalyticsRecommendationRule[]
    has_save_impact: boolean
    has_gain_impact: boolean
    has_invest_impact: boolean
    source_types: string[]
    data_gap_count: number
    server_data_gap_kinds: MarketingAnalyticsRecommendationsDataGapKind[]
    conversion_source: MarketingAnalyticsRecommendationsConversionSourceKind | null
    resolved_count: number
    detected_applied_count: number
    intro_shown: boolean
}

export type RecommendationsEntryPoint = 'button' | 'intro'

export type RecommendationsAction =
    | 'connect_google_ads'
    | 'connect_search_console'
    | 'manage_source'
    | 'view_instructions'
    | 'open_step_link'
    | 'show_resolved'
    | 'undo'
    | 'edit_conversion_goals'
    | 'edit_target_cpa'
    | 'open_utm_audit'

export type RecommendationsConversionSource = 'google_ads' | 'posthog'

export type RecommendationsActionLocation =
    | 'section_empty'
    | 'section_campaigns'
    | 'section_data_gaps'
    | 'modal_data_gaps'
    | 'modal_conversion_source'
    | 'rule_banner'
    | 'instructions'
    | 'modal'
    | 'toast'

/** Where a tab key lands once Setup absorbs it. Applied by the scene, which is what
 * knows whether Setup is rendering — with its flag off `integration-health` is still a
 * real tab and resolves on its own. */
export const SETUP_ABSORBED_TABS: Partial<Record<MarketingAnalyticsTab, SetupSection>> = {
    [MarketingAnalyticsTab.INTEGRATION_HEALTH]: SetupSection.INTEGRATION_HEALTH,
}

const EXTENDED_DRILL_DOWN_LEVELS = new Set<MarketingAnalyticsDrillDownLevel>([
    MarketingAnalyticsDrillDownLevel.Medium,
    MarketingAnalyticsDrillDownLevel.Content,
    MarketingAnalyticsDrillDownLevel.Term,
    MarketingAnalyticsDrillDownLevel.AdGroup,
    MarketingAnalyticsDrillDownLevel.Ad,
])

export enum MarketingSourceStatus {
    Warning = 'Warning',
    Error = 'Error',
    Success = 'Success',
}

export type SourceStatus = ExternalDataSchemaStatus | MarketingSourceStatus

/** How the cost chart splits its lines. Campaign needs the precomputed cost table, which carries campaign names. */
export type MarketingChartBreakdown = 'platform' | 'campaign'

const SETUP_WARNING_STATUSES: SourceStatus[] = [
    ExternalDataSchemaStatus.Failed,
    ExternalDataSchemaStatus.Cancelled,
    MarketingSourceStatus.Error,
    MarketingSourceStatus.Warning,
]

function getSourceStatus(
    source: { id: string; name: string; type: string; prefix?: string },
    nativeSources: ExternalDataSource[],
    validExternalTables: ExternalTable[],
    validationErrors: SourceValidationApi['errors_by_source']
): { status: SourceStatus; message: string } {
    const errors = validationErrors[source.id]
    const validationWarning = errors?.length
        ? {
              status: MarketingSourceStatus.Warning,
              message: `${errors.join(' ')} This source is excluded from the campaign table. ${source.type === 'native' ? 'Review its settings and fully resync the affected tables.' : 'Review its column mapping and table configuration.'}`,
          }
        : null
    const nativeSource = nativeSources.find((s) => s.id === source.id)
    if (nativeSource) {
        const requiredFields =
            NEEDED_FIELDS_FOR_NATIVE_MARKETING_ANALYTICS[
                nativeSource.source_type as keyof typeof NEEDED_FIELDS_FOR_NATIVE_MARKETING_ANALYTICS
            ] || []
        const schemas = requiredFields.map((fieldName) =>
            findSchemaByFieldName(nativeSource.schemas, fieldName, nativeSource.source_type)
        )

        const tableMessages = requiredFields.flatMap((fieldName, index) => {
            const schema = schemas[index]
            if (!schema) {
                return [`${fieldName}: not found. Check the source configuration.`]
            }
            if (!schema.should_sync) {
                return [`${schema.name}: import disabled. Enable this table in the source's Schemas tab.`]
            }
            switch (schema.status) {
                case ExternalDataSchemaStatus.Completed:
                    return []
                case ExternalDataSchemaStatus.Failed:
                    return [`${schema.name}: sync failed. Review the error in the source's Schemas tab.`]
                case ExternalDataSchemaStatus.Running:
                    return [`${schema.name}: syncing. Wait for the sync to finish.`]
                case ExternalDataSchemaStatus.Paused:
                    return [`${schema.name}: sync paused. Review the table in the source's Schemas tab.`]
                case ExternalDataSchemaStatus.Cancelled:
                    return [`${schema.name}: sync canceled. Review the table in the source's Schemas tab.`]
                default:
                    return [`${schema.name}: waiting for a completed sync. Check the source's Schemas tab.`]
            }
        })
        const message = tableMessages.join(' ')
        const disabledTables = schemas.filter((s) => s && !s.should_sync)
        const missingTables = schemas.filter((s) => !s)
        if (disabledTables.length > 0 || missingTables.length > 0) {
            return { status: MarketingSourceStatus.Warning, message }
        }

        const schemaStatuses = schemas.map((s) => s?.status).filter(Boolean)

        for (const status of [
            ExternalDataSchemaStatus.Failed,
            ExternalDataSchemaStatus.Running,
            ExternalDataSchemaStatus.Paused,
            ExternalDataSchemaStatus.Cancelled,
        ]) {
            if (schemaStatuses.includes(status)) {
                return { status, message }
            }
        }
        if (validationWarning) {
            return validationWarning
        }
        if (
            schemaStatuses.length === requiredFields.length &&
            schemaStatuses.every((status) => status === ExternalDataSchemaStatus.Completed)
        ) {
            return {
                status: ExternalDataSchemaStatus.Completed,
                message: 'Ready to use! All required fields have synced.',
            }
        }
        return { status: MarketingSourceStatus.Warning, message: message || 'Some required tables need to be synced' }
    }

    const externalTable = validExternalTables.find((t) => t.source_map_id === source.id)
    if (externalTable) {
        // Prioritize mapping status over sync status
        const hasMapping = externalTable.source_map && Object.keys(externalTable.source_map).length > 0

        if (!hasMapping) {
            return validationWarning ?? { status: MarketingSourceStatus.Warning, message: 'Needs column mapping' }
        }

        // For sources with schema_status (managed sources like BigQuery)
        if (externalTable.schema_status) {
            if (externalTable.schema_status === ExternalDataSchemaStatus.Completed) {
                return validationWarning ?? { status: ExternalDataSchemaStatus.Completed, message: 'Ready to use' }
            }
            if (externalTable.schema_status === ExternalDataSchemaStatus.Failed) {
                return { status: ExternalDataSchemaStatus.Failed, message: 'Table sync failed' }
            }
            if (externalTable.schema_status === ExternalDataSchemaStatus.Running) {
                return { status: ExternalDataSchemaStatus.Running, message: 'Table is syncing' }
            }
            if (externalTable.schema_status === ExternalDataSchemaStatus.Paused) {
                return { status: ExternalDataSchemaStatus.Paused, message: 'Table sync is paused' }
            }
            if (externalTable.schema_status === ExternalDataSchemaStatus.Cancelled) {
                return { status: ExternalDataSchemaStatus.Cancelled, message: 'Table sync is cancelled' }
            }
        }

        return validationWarning ?? { status: ExternalDataSchemaStatus.Completed, message: 'Ready to use' }
    }

    return { status: MarketingSourceStatus.Error, message: 'Unknown source status' }
}

export type ExternalTable = {
    name: string
    source_type: string
    id: string
    source_map_id: string
    source_prefix: string
    columns: { name: string; type: string }[]
    url_pattern: string
    sourceUrl: string
    external_type: DataWarehouseSettingsTab
    source_map: SourceMap | null
    schema_name: string
    dw_source_type: string
    schema_status?: string
}

export type NativeSource = {
    source: ExternalDataSource
    tables: DatabaseSchemaDataWarehouseTable[]
}

export interface DateFilterState extends DateRange {
    interval: IntervalType
}

const INITIAL_DATE_FROM = '-7d' as string | null
const INITIAL_DATE_TO = null as string | null
const INITIAL_INTERVAL = getDefaultInterval(INITIAL_DATE_FROM, INITIAL_DATE_TO)

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface marketingAnalyticsLogicValues {
    databaseFieldsComplete: boolean // databaseTableListLogic
    featureFlags: FeatureFlagsSet // featureFlagLogic
    conversion_goals: ConversionGoalFilter[] // marketingAnalyticsSettingsLogic
    filter_test_accounts: boolean // marketingAnalyticsSettingsLogic
    setupEntryPoint: SetupEntryPoint | null // marketingAnalyticsSettingsLogic
    sources_map: Record<string, SourceMap> // marketingAnalyticsSettingsLogic
    dataWarehouseSources: PaginatedResponse<ExternalDataSource> | null // sourceManagementLogic
    dataWarehouseSourcesLoading: boolean // sourceManagementLogic
    dataWarehouseTables: DatabaseSchemaDataWarehouseTable[] // sourceManagementLogic
    database: Required<DatabaseSchemaQueryResponse> | null // sourceManagementLogic
    baseCurrency: CurrencyCode // teamLogic
    _drillDownLevel: MarketingAnalyticsDrillDownLevel
    _integrationFilter: IntegrationFilter
    activeTab: MarketingAnalyticsTab
    allAvailableSources: {
        id: string
        name: string
        prefix?: string
        source_type: string
        type: string
    }[]
    allAvailableSourcesWithStatus: {
        id: string
        name: string
        prefix: string | undefined
        source_type: string
        status: SourceStatus
        statusMessage: string
        type: DataWarehouseSettingsTab | 'native'
    }[]
    allExternalTablesWithStatus: {
        columns: {
            name: string
            type: string
        }[]
        dw_source_type: string
        external_type: DataWarehouseSettingsTab
        id: string
        name: string
        schema_name: string
        schema_status?: string
        source_map: SourceMap | null
        source_map_id: string
        source_prefix: string
        source_type: string
        sourceUrl: string
        status: SourceStatus
        statusMessage: string
        url_pattern: string
    }[]
    canToggleConversionGoals: boolean
    chartBreakdown: MarketingChartBreakdown
    chartDisplayType: ChartDisplayType
    columnConfigModalVisible: boolean
    compareFilter: CompareFilter
    conversionGoalInput: ConversionGoalFilter
    conversionGoalModalVisible: boolean
    createMarketingDataWarehouseNodes: DataWarehouseNode[]
    dateFilter: {
        dateFrom: string | null
        dateTo: string | null
        interval: IntervalType
    }
    draftConversionGoal: ConversionGoalFilter | null
    drillDownLevel: MarketingAnalyticsDrillDownLevel
    externalTables: ExternalTable[]
    hasNoConfiguredSources: boolean
    hasSources: boolean
    hasSyncedMarketingSources: boolean
    includeConversionGoals: boolean
    initialized: boolean
    integrationFilter: IntegrationFilter
    isPerformanceTab: boolean
    loading: boolean
    marketingChartSourceIds: string[]
    marketingDataWarehouseSeries: {
        node: DataWarehouseNode
        sourceId: string
    }[]
    marketingDataWarehouseTables: DatabaseSchemaDataWarehouseTable[] | null
    nativeSources: ExternalDataSource[]
    nativeSourcesHierarchyStatus: NativeSourceHierarchyStatus[]
    optionsOpen: boolean
    overviewQuery: MarketingAnalyticsAggregatedQuery
    setupEnabled: boolean
    setupSection: SetupSection
    setupWarningCount: number
    shouldFilterTestAccounts: boolean
    showConversionGoals: boolean
    sourceValidation: SourceValidationApi
    sourceValidationError: string | null
    sourceValidationErrors: SourceValidationApi['errors_by_source']
    sourceValidationLoading: boolean
    sourcesInitialLoading: boolean
    tileColumnSelection: validColumnsForTiles
    unconfiguredNativeSources: ExternalDataSource[]
    uniqueConversionGoalName: string
    validExternalTables: ExternalTable[]
    validNativeSources: NativeSource[]
    validSourcesMap: {
        [x: string]: SourceMap
    } | null
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface marketingAnalyticsLogicActions {
    reloadAll: () => {} // dataNodeCollectionLogic
    addOrUpdateConversionGoal: (conversionGoal: ConversionGoalFilter) => {
        conversionGoal: ConversionGoalFilter
    } // marketingAnalyticsSettingsLogic
    setSetupEntryPoint: (entryPoint: SetupEntryPoint | null) => {
        entryPoint: SetupEntryPoint | null
    } // marketingAnalyticsSettingsLogic
    updateFilterTestAccounts: (filterTestAccounts: boolean) => {
        filterTestAccounts: boolean
    } // marketingAnalyticsSettingsLogic
    loadDatabase: (
        args_0?:
            | {
                  force?: boolean
                  shallow?: boolean
              }
            | undefined
    ) => {
        force?: boolean
        shallow?: boolean
    } // sourceManagementLogic
    loadSources: () => {
        value: true
    } // sourceManagementLogic
    loadSourcesFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    } // sourceManagementLogic
    loadSourcesSuccess: (
        dataWarehouseSources:
            | PaginatedResponse<ExternalDataSource>
            | {
                  count: number
                  next: null
                  previous: null
                  results: never[]
              },
        payload?:
            | {
                  value: true
              }
            | undefined
    ) => {
        dataWarehouseSources:
            | PaginatedResponse<ExternalDataSource>
            | {
                  count: number
                  next: null
                  previous: null
                  results: never[]
              }
        payload?: {
            value: true
        }
    } // sourceManagementLogic
    addProductIntent: (properties: ProductIntentProperties) => ProductIntentProperties // teamLogic
    applyConversionGoal: () => {
        value: true
    }
    clearConversionGoal: () => {
        value: true
    }
    hideColumnConfigModal: () => {
        value: true
    }
    hideConversionGoalModal: () => {
        value: true
    }
    loadConversionGoal: (goal: ConversionGoalFilter) => {
        goal: ConversionGoalFilter
    }
    loadSourceValidation: (_: void) => void
    loadSourceValidationFailure: (
        error: string,
        errorObject?: any
    ) => {
        error: string
        errorObject?: any
    }
    loadSourceValidationSuccess: (
        sourceValidation: SourceValidationApi,
        payload?: void
    ) => {
        sourceValidation: SourceValidationApi
        payload?: void
    }
    openSetup: (
        section: SetupSection,
        entryPoint: SetupEntryPoint
    ) => {
        entryPoint: SetupEntryPoint
        section: SetupSection
    }
    reportDashboardControlUsed: (
        section: string,
        control: string,
        value?: boolean | string
    ) => {
        control: string
        section: string
        value: boolean | string | undefined
    }
    reportDashboardSectionViewed: (
        section: string,
        configured: DashboardGoalsConfigured
    ) => {
        configured: DashboardGoalsConfigured
        section: string
    }
    reportRecommendationResolved: (
        rule: MarketingAnalyticsRecommendationRule,
        level: MarketingAnalyticsRecommendationLevel,
        resolution: MarketingAnalyticsRecommendationResolutionState
    ) => {
        level: MarketingAnalyticsRecommendationLevel
        resolution: MarketingAnalyticsRecommendationResolutionState
        rule: MarketingAnalyticsRecommendationRule
    }
    reportRecommendationRestored: (
        rule: MarketingAnalyticsRecommendationRule,
        level: MarketingAnalyticsRecommendationLevel,
        resolution: MarketingAnalyticsRecommendationResolutionState
    ) => {
        level: MarketingAnalyticsRecommendationLevel
        resolution: MarketingAnalyticsRecommendationResolutionState
        rule: MarketingAnalyticsRecommendationRule
    }
    reportRecommendationsActionClicked: (
        action: RecommendationsAction,
        location: RecommendationsActionLocation,
        rule?: MarketingAnalyticsRecommendationRule
    ) => {
        action: RecommendationsAction
        location: RecommendationsActionLocation
        rule: MarketingAnalyticsRecommendationRule | undefined
    }
    reportRecommendationsClosed: (rule: MarketingAnalyticsRecommendationRule | null) => {
        rule: MarketingAnalyticsRecommendationRule | null
    }
    reportRecommendationsConversionSourceChanged: (
        source: RecommendationsConversionSource,
        goalCount: number
    ) => {
        source: RecommendationsConversionSource
        goalCount: number
    }
    reportRecommendationsIntroDismissed: () => {
        value: true
    }
    reportRecommendationsOpened: (
        entryPoint: RecommendationsEntryPoint,
        recommendationCount: number
    ) => {
        entryPoint: RecommendationsEntryPoint
        recommendationCount: number
    }
    reportRecommendationsRuleSelected: (
        rule: MarketingAnalyticsRecommendationRule,
        ruleRecommendationCount: number
    ) => {
        rule: MarketingAnalyticsRecommendationRule
        ruleRecommendationCount: number
    }
    reportRecommendationsShown: (properties: RecommendationsShownProperties) => {
        properties: RecommendationsShownProperties
    }
    reportSearchNewTagShown: () => {
        value: true
    }
    reportTabSelected: (
        tab: MarketingAnalyticsTab,
        previousTab: MarketingAnalyticsTab,
        searchNewTagVisible: boolean
    ) => {
        previousTab: MarketingAnalyticsTab
        searchNewTagVisible: boolean
        tab: MarketingAnalyticsTab
    }
    saveConversionGoal: () => {
        value: true
    }
    setActiveTab: (tab: MarketingAnalyticsTab) => {
        tab: MarketingAnalyticsTab
    }
    setChartBreakdown: (chartBreakdown: MarketingChartBreakdown) => {
        chartBreakdown: MarketingChartBreakdown
    }
    setChartDisplayType: (chartDisplayType: ChartDisplayType) => {
        chartDisplayType: ChartDisplayType
    }
    setCompareFilter: (compareFilter: CompareFilter) => {
        compareFilter: CompareFilter
    }
    setConversionGoalInput: (goal: ConversionGoalFilter) => {
        goal: ConversionGoalFilter
    }
    setDateInterval: (interval: IntervalType) => {
        interval: IntervalType
    }
    setDates: (
        dateFrom: string | null,
        dateTo: string | null
    ) => {
        dateFrom: string | null
        dateTo: string | null
    }
    setDatesAndInterval: (
        dateFrom: string | null,
        dateTo: string | null,
        interval: IntervalType
    ) => {
        dateFrom: string | null
        dateTo: string | null
        interval: IntervalType
    }
    setDraftConversionGoal: (goal: ConversionGoalFilter | null) => {
        goal: ConversionGoalFilter | null
    }
    setDrillDownLevel: (level: MarketingAnalyticsDrillDownLevel) => {
        level: MarketingAnalyticsDrillDownLevel
    }
    setInitialized: () => {
        value: true
    }
    setIntegrationFilter: (integrationFilter: IntegrationFilter) => {
        integrationFilter: IntegrationFilter
    }
    setOptionsOpen: (optionsOpen: boolean) => {
        optionsOpen: boolean
    }
    setSetupSection: (section: SetupSection) => {
        section: SetupSection
    }
    setShowConversionGoals: (include: boolean) => {
        include: boolean
    }
    setTileColumnSelection: (column: validColumnsForTiles) => {
        column: validColumnsForTiles
    }
    showColumnConfigModal: () => {
        value: true
    }
    showConversionGoalModal: () => {
        value: true
    }
    syncFromUrl: (params: {
        chartDisplayType?: ChartDisplayType
        compare?: boolean
        compare_to?: string
        dateFrom?: string | null
        dateTo?: string | null
        drillDownLevel?: MarketingAnalyticsDrillDownLevel
        includeNonIntegrated?: boolean
        integrationSourceIds?: string[]
        interval?: IntervalType
        tileColumnSelection?: string
    }) => {
        params: {
            chartDisplayType?: ChartDisplayType
            compare?: boolean
            compare_to?: string
            dateFrom?: string | null
            dateTo?: string | null
            drillDownLevel?: MarketingAnalyticsDrillDownLevel
            includeNonIntegrated?: boolean
            integrationSourceIds?: string[]
            interval?: IntervalType
            tileColumnSelection?: string
        }
    }
}

// Generated by kea-typegen. Update if you're an agent, ignore if you're human.
export interface marketingAnalyticsLogicMeta {
    __keaTypeGenInternalSelectorTypes: {
        setupEnabled: (featureFlags: FeatureFlagsSet) => boolean
        isPerformanceTab: (activeTab: MarketingAnalyticsTab, featureFlags: FeatureFlagsSet) => boolean
        canToggleConversionGoals: (
            activeTab: MarketingAnalyticsTab,
            isPerformanceTab: boolean,
            conversion_goals: ConversionGoalFilter[],
            draftConversionGoal: ConversionGoalFilter | null
        ) => boolean
        setupWarningCount: (
            allAvailableSourcesWithStatus: {
                id: string
                name: string
                prefix: string | undefined
                source_type: string
                status: SourceStatus
                statusMessage: string
                type: DataWarehouseSettingsTab | 'native'
            }[],
            sourceValidationError: string | null,
            conversion_goals: ConversionGoalFilter[]
        ) => number
        includeConversionGoals: (canToggleConversionGoals: boolean, showConversionGoals: boolean) => boolean
        integrationFilter: (_integrationFilter: IntegrationFilter) => IntegrationFilter
        drillDownLevel: (
            _drillDownLevel: MarketingAnalyticsDrillDownLevel,
            featureFlags: FeatureFlagsSet
        ) => MarketingAnalyticsDrillDownLevel
        validSourcesMap: (sources_map: Record<string, SourceMap>) => {
            [x: string]: SourceMap
        } | null
        marketingDataWarehouseTables: (
            database: Required<DatabaseSchemaQueryResponse> | null,
            databaseFieldsComplete: boolean
        ) => DatabaseSchemaDataWarehouseTable[] | null
        externalTables: (
            marketingDataWarehouseTables: DatabaseSchemaDataWarehouseTable[] | null,
            sources_map: Record<string, SourceMap>,
            dataWarehouseSources: PaginatedResponse<ExternalDataSource> | null
        ) => ExternalTable[]
        validExternalTables: (
            externalTables: ExternalTable[],
            validSourcesMap: {
                [x: string]: SourceMap
            } | null
        ) => ExternalTable[]
        nativeSources: (
            dataWarehouseSources: PaginatedResponse<ExternalDataSource> | null,
            featureFlags: FeatureFlagsSet
        ) => ExternalDataSource[]
        validNativeSources: (
            nativeSources: ExternalDataSource[],
            marketingDataWarehouseTables: DatabaseSchemaDataWarehouseTable[] | null
        ) => NativeSource[]
        unconfiguredNativeSources: (
            nativeSources: ExternalDataSource[],
            validNativeSources: NativeSource[]
        ) => ExternalDataSource[]
        uniqueConversionGoalName: (
            conversionGoalInput: ConversionGoalFilter,
            conversion_goals: ConversionGoalFilter[]
        ) => string
        nativeSourcesHierarchyStatus: (validNativeSources: NativeSource[]) => NativeSourceHierarchyStatus[]
        loading: (dataWarehouseSourcesLoading: boolean) => boolean
        sourcesInitialLoading: (
            dataWarehouseSourcesLoading: boolean,
            dataWarehouseSources: PaginatedResponse<ExternalDataSource> | null
        ) => boolean
        allAvailableSources: (
            validExternalTables: ExternalTable[],
            validNativeSources: NativeSource[]
        ) => {
            id: string
            name: string
            prefix?: string
            source_type: string
            type: string
        }[]
        sourceValidationErrors: (sourceValidation: SourceValidationApi) => SourceValidationApi['errors_by_source']
        allAvailableSourcesWithStatus: (
            allExternalTablesWithStatus: {
                columns: {
                    name: string
                    type: string
                }[]
                dw_source_type: string
                external_type: DataWarehouseSettingsTab
                id: string
                name: string
                schema_name: string
                schema_status?: string
                source_map: SourceMap | null
                source_map_id: string
                source_prefix: string
                source_type: string
                sourceUrl: string
                status: SourceStatus
                statusMessage: string
                url_pattern: string
            }[]
        ) => {
            id: string
            name: string
            prefix: string | undefined
            source_type: string
            status: SourceStatus
            statusMessage: string
            type: DataWarehouseSettingsTab | 'native'
        }[]
        hasNoConfiguredSources: (
            validExternalTables: ExternalTable[],
            validNativeSources: NativeSource[],
            loading: boolean,
            marketingDataWarehouseTables: DatabaseSchemaDataWarehouseTable[] | null
        ) => boolean
        hasSyncedMarketingSources: (validExternalTables: ExternalTable[], validNativeSources: NativeSource[]) => boolean
        hasSources: (validExternalTables: ExternalTable[], validNativeSources: NativeSource[]) => boolean
        allExternalTablesWithStatus: (
            externalTables: ExternalTable[],
            nativeSources: ExternalDataSource[],
            sourceValidationErrors: SourceValidationApiErrorsBySource
        ) => {
            columns: {
                name: string
                type: string
            }[]
            dw_source_type: string
            external_type: DataWarehouseSettingsTab
            id: string
            name: string
            schema_name: string
            schema_status?: string
            source_map: SourceMap | null
            source_map_id: string
            source_prefix: string
            source_type: string
            sourceUrl: string
            status: SourceStatus
            statusMessage: string
            url_pattern: string
        }[]
        marketingDataWarehouseSeries: (
            validExternalTables: ExternalTable[],
            baseCurrency: CurrencyCode,
            validNativeSources: NativeSource[],
            tileColumnSelection: validColumnsForTiles,
            integrationFilter: IntegrationFilter
        ) => {
            node: DataWarehouseNode
            sourceId: string
        }[]
        createMarketingDataWarehouseNodes: (
            marketingDataWarehouseSeries: {
                node: DataWarehouseNode
                sourceId: string
            }[]
        ) => DataWarehouseNode[]
        marketingChartSourceIds: (
            marketingDataWarehouseSeries: {
                node: DataWarehouseNode
                sourceId: string
            }[]
        ) => string[]
        shouldFilterTestAccounts: (filter_test_accounts: boolean) => boolean
        overviewQuery: (
            dateFilter: {
                dateFrom: string | null
                dateTo: string | null
                interval: IntervalType
            },
            compareFilter: CompareFilter,
            draftConversionGoal: ConversionGoalFilter | null,
            integrationFilter: IntegrationFilter,
            shouldFilterTestAccounts: boolean
        ) => MarketingAnalyticsAggregatedQuery
    }
}

export type marketingAnalyticsLogicType = MakeLogicType<
    marketingAnalyticsLogicValues,
    marketingAnalyticsLogicActions,
    Record<string, any>,
    marketingAnalyticsLogicMeta
>

export const marketingAnalyticsLogic = kea<marketingAnalyticsLogicType>([
    path(['scenes', 'webAnalytics', 'marketingAnalyticsLogic']),
    connect(() => ({
        values: [
            teamLogic,
            ['baseCurrency'],
            marketingAnalyticsSettingsLogic,
            ['sources_map', 'conversion_goals', 'filter_test_accounts', 'setupEntryPoint'],
            sourceManagementLogic,
            ['database', 'dataWarehouseTables', 'dataWarehouseSourcesLoading', 'dataWarehouseSources'],
            databaseTableListLogic,
            ['databaseFieldsComplete'],
            featureFlagLogic,
            ['featureFlags'],
        ],
        actions: [
            sourceManagementLogic,
            ['loadSources', 'loadSourcesSuccess', 'loadSourcesFailure', 'loadDatabase'],
            dataNodeCollectionLogic({ key: MARKETING_ANALYTICS_DATA_COLLECTION_NODE_ID }),
            ['reloadAll'],
            marketingAnalyticsSettingsLogic,
            ['addOrUpdateConversionGoal', 'updateFilterTestAccounts', 'setSetupEntryPoint'],
            teamLogic,
            ['addProductIntent'],
        ],
    })),
    loaders(() => ({
        sourceValidation: [
            { errors_by_source: {} } as SourceValidationApi,
            {
                loadSourceValidation: async (_: void, breakpoint) => {
                    await breakpoint(100)
                    const result = await marketingAnalyticsSourceValidationRetrieve(
                        String(teamLogic.values.currentTeamId)
                    )
                    breakpoint()
                    return result
                },
            },
        ],
    })),
    actions({
        setShowConversionGoals: (include: boolean) => ({ include }),
        setActiveTab: (tab: MarketingAnalyticsTab) => ({ tab }),
        setSetupSection: (section: SetupSection) => ({ section }),
        openSetup: (section: SetupSection, entryPoint: SetupEntryPoint) => ({ section, entryPoint }),
        reportDashboardSectionViewed: (section: string, configured: DashboardGoalsConfigured) => ({
            section,
            configured,
        }),
        reportDashboardControlUsed: (section: string, control: string, value?: string | boolean) => ({
            section,
            control,
            value,
        }),
        reportRecommendationsShown: (properties: RecommendationsShownProperties) => ({ properties }),
        reportRecommendationsOpened: (entryPoint: RecommendationsEntryPoint, recommendationCount: number) => ({
            entryPoint,
            recommendationCount,
        }),
        reportRecommendationsIntroDismissed: true,
        reportRecommendationsRuleSelected: (
            rule: MarketingAnalyticsRecommendationRule,
            ruleRecommendationCount: number
        ) => ({ rule, ruleRecommendationCount }),
        reportRecommendationsClosed: (rule: MarketingAnalyticsRecommendationRule | null) => ({ rule }),
        reportRecommendationResolved: (
            rule: MarketingAnalyticsRecommendationRule,
            level: MarketingAnalyticsRecommendationLevel,
            resolution: MarketingAnalyticsRecommendationResolutionState
        ) => ({ rule, level, resolution }),
        reportRecommendationRestored: (
            rule: MarketingAnalyticsRecommendationRule,
            level: MarketingAnalyticsRecommendationLevel,
            resolution: MarketingAnalyticsRecommendationResolutionState
        ) => ({ rule, level, resolution }),
        reportRecommendationsActionClicked: (
            action: RecommendationsAction,
            location: RecommendationsActionLocation,
            rule?: MarketingAnalyticsRecommendationRule
        ) => ({ action, location, rule }),
        reportRecommendationsConversionSourceChanged: (source: RecommendationsConversionSource, goalCount: number) => ({
            source,
            goalCount,
        }),
        reportTabSelected: (
            tab: MarketingAnalyticsTab,
            previousTab: MarketingAnalyticsTab,
            searchNewTagVisible: boolean
        ) => ({ tab, previousTab, searchNewTagVisible }),
        reportSearchNewTagShown: true,

        // Low-level state setters (used by listeners)
        setDraftConversionGoal: (goal: ConversionGoalFilter | null) => ({ goal }),
        setConversionGoalInput: (goal: ConversionGoalFilter) => ({ goal }),

        // User intent actions (used by components)
        applyConversionGoal: true,
        saveConversionGoal: true,
        clearConversionGoal: true,
        loadConversionGoal: (goal: ConversionGoalFilter) => ({ goal }),

        setCompareFilter: (compareFilter: CompareFilter) => ({ compareFilter }),
        setDates: (dateFrom: string | null, dateTo: string | null) => ({ dateFrom, dateTo }),
        setDateInterval: (interval: IntervalType) => ({ interval }),
        setDatesAndInterval: (dateFrom: string | null, dateTo: string | null, interval: IntervalType) => ({
            dateFrom,
            dateTo,
            interval,
        }),
        setIntegrationFilter: (integrationFilter: IntegrationFilter) => ({ integrationFilter }),
        setOptionsOpen: (optionsOpen: boolean) => ({ optionsOpen }),
        // Internal action for URL sync - updates state without triggering actionToUrl
        syncFromUrl: (params: {
            dateFrom?: string | null
            dateTo?: string | null
            interval?: IntervalType
            compare?: boolean
            compare_to?: string
            integrationSourceIds?: string[]
            includeNonIntegrated?: boolean
            chartDisplayType?: ChartDisplayType
            tileColumnSelection?: string
            drillDownLevel?: MarketingAnalyticsDrillDownLevel
        }) => ({ params }),
        showColumnConfigModal: true,
        hideColumnConfigModal: true,
        showConversionGoalModal: true,
        hideConversionGoalModal: true,
        setChartDisplayType: (chartDisplayType: ChartDisplayType) => ({ chartDisplayType }),
        setChartBreakdown: (chartBreakdown: MarketingChartBreakdown) => ({ chartBreakdown }),
        setTileColumnSelection: (column: validColumnsForTiles) => ({ column }),
        setDrillDownLevel: (level: MarketingAnalyticsDrillDownLevel) => ({ level }),
        setInitialized: true,
    }),
    reducers(() => {
        const persistConfig = buildTeamScopedPersistenceConfig()

        return {
            sourceValidationError: [
                null as string | null,
                {
                    loadSourceValidationSuccess: () => null,
                    loadSourceValidationFailure: (_, { error }) => error,
                },
            ],
            showConversionGoals: [true, { setShowConversionGoals: (_, { include }) => include }],
            activeTab: [
                MarketingAnalyticsTab.DASHBOARD as MarketingAnalyticsTab,
                {
                    setActiveTab: (_, { tab }) => tab,
                },
            ],
            setupSection: [
                DEFAULT_SETUP_SECTION as SetupSection,
                {
                    setSetupSection: (_, { section }) => section,
                },
            ],
            initialized: [
                false,
                {
                    setInitialized: () => true,
                },
            ],
            draftConversionGoal: [
                null as ConversionGoalFilter | null,
                {
                    setDraftConversionGoal: (_, { goal }) => goal,
                },
            ],
            conversionGoalInput: [
                {
                    ...defaultConversionGoalFilter,
                    conversion_goal_id: uuid(),
                    conversion_goal_name: '',
                } as ConversionGoalFilter,
                {
                    setConversionGoalInput: (_, { goal }) => goal,
                },
            ],
            compareFilter: [
                { compare: true } as CompareFilter,
                persistConfig,
                {
                    setCompareFilter: (_, { compareFilter }) => compareFilter,
                    syncFromUrl: (state, { params }) => {
                        if (params.compare === undefined && params.compare_to === undefined) {
                            return state
                        }
                        return {
                            ...state,
                            ...(params.compare !== undefined ? { compare: params.compare } : {}),
                            ...(params.compare_to !== undefined ? { compare_to: params.compare_to } : {}),
                        }
                    },
                },
            ],
            optionsOpen: [false as boolean, { setOptionsOpen: (_, { optionsOpen }) => optionsOpen }],
            _integrationFilter: [
                { integrationSourceIds: [] } as IntegrationFilter,
                // pinned: localStorage key. Kea derives it from the reducer name, so the rename above
                // would otherwise point it at a fresh key. That resets a selection someone already made,
                // and strands the unreadable value under the old key for a rollback to find again.
                { ...persistConfig, storageKey: 'scenes.webAnalytics.marketingAnalyticsLogic.integrationFilter' },
                {
                    setIntegrationFilter: (_, { integrationFilter }) => integrationFilter,
                    syncFromUrl: (state, { params }) => {
                        if (!params.integrationSourceIds && params.includeNonIntegrated === undefined) {
                            return state
                        }
                        return {
                            integrationSourceIds: params.integrationSourceIds ?? state.integrationSourceIds,
                            includeNonIntegrated: params.includeNonIntegrated ?? state.includeNonIntegrated,
                        }
                    },
                },
            ],
            dateFilter: [
                {
                    dateFrom: INITIAL_DATE_FROM,
                    dateTo: INITIAL_DATE_TO,
                    interval: INITIAL_INTERVAL,
                },
                persistConfig,
                {
                    setDates: (_, { dateFrom, dateTo }) => {
                        if (dateTo && !isValidRelativeOrAbsoluteDate(dateTo)) {
                            dateTo = INITIAL_DATE_TO
                        }
                        if (dateFrom && !isValidRelativeOrAbsoluteDate(dateFrom)) {
                            dateFrom = INITIAL_DATE_FROM
                        }
                        return {
                            dateFrom,
                            dateTo,
                            interval: getDefaultInterval(dateFrom, dateTo),
                        }
                    },
                    setDateInterval: (state, { interval }) => {
                        const { dateFrom, dateTo } = updateDatesWithInterval(interval, state.dateFrom, state.dateTo)
                        return {
                            dateFrom,
                            dateTo,
                            interval,
                        }
                    },
                    setDatesAndInterval: (_, { dateFrom, dateTo, interval }) => {
                        if (!dateFrom && !dateTo) {
                            dateFrom = INITIAL_DATE_FROM
                            dateTo = INITIAL_DATE_TO
                        }
                        if (dateTo && !isValidRelativeOrAbsoluteDate(dateTo)) {
                            dateTo = INITIAL_DATE_TO
                        }
                        if (dateFrom && !isValidRelativeOrAbsoluteDate(dateFrom)) {
                            dateFrom = INITIAL_DATE_FROM
                        }
                        return {
                            dateFrom,
                            dateTo,
                            interval: interval || getDefaultInterval(dateFrom, dateTo),
                        }
                    },
                    syncFromUrl: (state, { params }) => {
                        if (
                            params.dateFrom === undefined &&
                            params.dateTo === undefined &&
                            params.interval === undefined
                        ) {
                            return state
                        }
                        const dateFrom = params.dateFrom ?? state.dateFrom
                        const dateTo = params.dateTo !== undefined ? params.dateTo : state.dateTo
                        const interval = params.interval ?? state.interval
                        return { dateFrom, dateTo, interval }
                    },
                },
            ],
            columnConfigModalVisible: [
                false,
                {
                    showColumnConfigModal: () => true,
                    hideColumnConfigModal: () => false,
                },
            ],
            conversionGoalModalVisible: [
                false,
                {
                    showConversionGoalModal: () => true,
                    hideConversionGoalModal: () => false,
                },
            ],
            chartBreakdown: [
                'platform' as MarketingChartBreakdown,
                persistConfig,
                {
                    setChartBreakdown: (_, { chartBreakdown }) => chartBreakdown,
                },
            ],
            chartDisplayType: [
                ChartDisplayType.ActionsLineGraph as ChartDisplayType,
                persistConfig,
                {
                    setChartDisplayType: (_, { chartDisplayType }) => chartDisplayType,
                    syncFromUrl: (state, { params }) =>
                        params.chartDisplayType !== undefined ? params.chartDisplayType : state,
                },
            ],
            tileColumnSelection: [
                MarketingAnalyticsColumnsSchemaNames.Cost as validColumnsForTiles,
                persistConfig,
                {
                    setTileColumnSelection: (_, { column }) => column,
                    syncFromUrl: (state, { params }) =>
                        params.tileColumnSelection !== undefined
                            ? (params.tileColumnSelection as validColumnsForTiles)
                            : state,
                },
            ],
            _drillDownLevel: [
                MarketingAnalyticsDrillDownLevel.Campaign as MarketingAnalyticsDrillDownLevel,
                persistConfig,
                {
                    setDrillDownLevel: (_, { level }) => level,
                    syncFromUrl: (state, { params }) =>
                        params.drillDownLevel !== undefined ? params.drillDownLevel : state,
                },
            ],
        }
    }),
    selectors({
        setupEnabled: [
            (s) => [s.featureFlags],
            (featureFlags: FeatureFlagsSet): boolean => !!featureFlags[FEATURE_FLAGS.MARKETING_ANALYTICS_SETUP],
        ],
        isPerformanceTab: [
            (s) => [s.activeTab, s.featureFlags],
            (activeTab: MarketingAnalyticsTab, featureFlags: FeatureFlagsSet): boolean =>
                activeTab === MarketingAnalyticsTab.SEARCH_PERFORMANCE &&
                !!featureFlags[FEATURE_FLAGS.MARKETING_ANALYTICS_ORGANIC_KEYWORDS],
        ],
        canToggleConversionGoals: [
            (s) => [s.activeTab, s.isPerformanceTab, s.conversion_goals, s.draftConversionGoal],
            (
                activeTab: MarketingAnalyticsTab,
                isPerformanceTab: boolean,
                goals: ConversionGoalFilter[],
                draft: ConversionGoalFilter | null
            ): boolean =>
                (isPerformanceTab || activeTab === MarketingAnalyticsTab.DASHBOARD) && (goals.length > 0 || !!draft),
        ],
        setupWarningCount: [
            (s) => [s.allAvailableSourcesWithStatus, s.sourceValidationError, s.conversion_goals],
            (
                sources: { status: SourceStatus }[],
                sourceValidationError: string | null,
                goals: ConversionGoalFilter[]
            ): number =>
                sources.filter(({ status }) => SETUP_WARNING_STATUSES.includes(status)).length +
                (sourceValidationError ? 1 : 0) +
                validateConversionGoals(goals).length,
        ],
        includeConversionGoals: [
            (s) => [s.canToggleConversionGoals, s.showConversionGoals],
            (canToggle: boolean, include: boolean): boolean => !canToggle || include,
        ],
        integrationFilter: [
            (s) => [s._integrationFilter],
            (stored: IntegrationFilter): IntegrationFilter => sanitizeIntegrationFilter(stored),
        ],
        drillDownLevel: [
            (s) => [s._drillDownLevel, s.featureFlags],
            (level: MarketingAnalyticsDrillDownLevel, featureFlags: Record<string, boolean | string>) => {
                if (
                    EXTENDED_DRILL_DOWN_LEVELS.has(level) &&
                    !featureFlags[FEATURE_FLAGS.MARKETING_ANALYTICS_EXTENDED_DRILL_DOWN]
                ) {
                    return MarketingAnalyticsDrillDownLevel.Campaign
                }
                return level
            },
        ],
        validSourcesMap: [
            (s) => [s.sources_map],
            (sources_map: Record<string, SourceMap>) => {
                if (!sources_map || Object.keys(sources_map).length === 0) {
                    return null
                }

                const validSourcesMap = { ...sources_map }
                const requiredColumns = Object.values(MarketingAnalyticsColumnsSchemaNames).filter(
                    (column_name: MarketingAnalyticsColumnsSchemaNames) =>
                        MARKETING_ANALYTICS_SCHEMA[column_name].required
                )

                requiredColumns.forEach((column_name: MarketingAnalyticsColumnsSchemaNames) => {
                    Object.entries(validSourcesMap).forEach(([tableId, fieldMapping]: [string, any]) => {
                        const mapping = fieldMapping?.[column_name]
                        const isValidMapping = mapping && typeof mapping === 'string' && mapping.trim() !== ''

                        if (!isValidMapping) {
                            delete validSourcesMap[tableId]
                        }
                    })
                })

                if (Object.keys(validSourcesMap).length === 0) {
                    return null
                }
                return validSourcesMap
            },
        ],
        // `dataWarehouseTables` is empty during every schema load, including the reloads after a sync.
        // The loader keeps the previous schema meanwhile, so read it directly. Null until the first one lands.
        marketingDataWarehouseTables: [
            (s) => [s.database, s.databaseFieldsComplete],
            (
                database: Required<DatabaseSchemaQueryResponse> | null,
                databaseFieldsComplete: boolean
            ): DatabaseSchemaDataWarehouseTable[] | null =>
                database?.tables && databaseFieldsComplete
                    ? Object.values(database.tables).filter(
                          (table): table is DatabaseSchemaDataWarehouseTable => table.type === 'data_warehouse'
                      )
                    : null,
            { resultEqualityCheck: objectsEqual },
        ],
        externalTables: [
            (s) => [s.marketingDataWarehouseTables, s.sources_map, s.dataWarehouseSources],
            (
                dataWarehouseTables: DatabaseSchemaDataWarehouseTable[] | null,
                sources_map: Record<string, SourceMap>,
                dataWarehouseSources: null | import('../../../../../../lib/api').PaginatedResponse<ExternalDataSource>
            ) => {
                const externalTables: ExternalTable[] = []
                if (dataWarehouseTables?.length) {
                    dataWarehouseTables.forEach((table) => {
                        if (!table.fields) {
                            return
                        }
                        const dataWarehouseSource = dataWarehouseSources?.results.find((source: any) =>
                            source.schemas
                                .map((schema: DatabaseSchemaDataWarehouseTable) => schema.id)
                                .includes(table.schema?.id)
                        )
                        const isDataWarehouse = !!table.schema
                        const tableType = isDataWarehouse
                            ? DataWarehouseSettingsTab.Managed
                            : DataWarehouseSettingsTab.SelfManaged
                        const sourceMapId = getSourceMapId(table, sources_map)

                        externalTables.push({
                            ...table,
                            name: table.name,
                            url_pattern: table.url_pattern || '',
                            // An adopted table reads PostHog's storage, so only its source names the provider.
                            source_type: table.source?.source_type || mapUrlToProvider(table.url_pattern),
                            source_map_id: sourceMapId,
                            source_prefix: table.source?.prefix || '',
                            columns: Object.keys(table.fields).map((field) => ({
                                name: table.fields[field].hogql_value,
                                type: table.fields[field].type,
                            })),
                            sourceUrl: urls.dataWarehouseSource(
                                `${tableType}-${dataWarehouseSource?.id || table.source?.id || table.id}`
                            ),
                            external_type: tableType,
                            source_map: sources_map?.[sourceMapId] ?? null,
                            schema_name: table.schema?.name || table.name,
                            dw_source_type: tableType,
                            schema_status: table.schema?.status,
                        })
                    })
                }

                return externalTables
            },
        ],
        validExternalTables: [
            (s) => [s.externalTables, s.validSourcesMap],
            (externalTables: ExternalTable[], validSourcesMap: Record<string, SourceMap> | null): ExternalTable[] => {
                if (!validSourcesMap || Object.keys(validSourcesMap).length === 0) {
                    return []
                }

                return externalTables.filter((table) => validSourcesMap[table.source_map_id])
            },
        ],
        nativeSources: [
            (s) => [s.dataWarehouseSources, s.featureFlags],
            (
                dataWarehouseSources: PaginatedResponse<ExternalDataSource> | null,
                featureFlags: FeatureFlagsSet
            ): ExternalDataSource[] => {
                const enabledSources = getEnabledNativeMarketingSources(featureFlags)
                return (
                    dataWarehouseSources?.results.filter((source) =>
                        enabledSources.includes(source.source_type as NativeMarketingSource)
                    ) ?? []
                )
            },
        ],
        validNativeSources: [
            (s) => [s.nativeSources, s.marketingDataWarehouseTables],
            (
                nativeSources: ExternalDataSource[],
                dataWarehouseTables: DatabaseSchemaDataWarehouseTable[] | null
            ): NativeSource[] => {
                return nativeSources.reduce((validNativeSources: NativeSource[], source) => {
                    const requiredFields =
                        NEEDED_FIELDS_FOR_NATIVE_MARKETING_ANALYTICS[source.source_type as NativeMarketingSource] || []

                    const syncingSchemas = requiredFields.filter((fieldName) => {
                        const schema = findSchemaByFieldName(source.schemas, fieldName, source.source_type)
                        return schema?.should_sync ?? false
                    })

                    const isValid = requiredFields.length > 0 && syncingSchemas.length === requiredFields.length

                    if (isValid) {
                        const tables =
                            dataWarehouseTables?.filter((table) =>
                                source.schemas.some((schema) => schema.id === table.schema?.id)
                            ) ?? []

                        validNativeSources.push({
                            source,
                            tables,
                        })
                    }
                    return validNativeSources
                }, [])
            },
        ],
        unconfiguredNativeSources: [
            (s) => [s.nativeSources, s.validNativeSources],
            (nativeSources: ExternalDataSource[], validNativeSources: NativeSource[]): ExternalDataSource[] => {
                const validIds = new Set(validNativeSources.map(({ source }) => source.id))
                return nativeSources.filter((source) => !validIds.has(source.id))
            },
        ],
        uniqueConversionGoalName: [
            (s) => [s.conversionGoalInput, s.conversion_goals],
            (conversionGoalInput: ConversionGoalFilter | null, conversion_goals: ConversionGoalFilter[]): string => {
                const baseName = conversionGoalInput?.conversion_goal_name || conversionGoalInput?.name || 'No name'
                const existingNames = conversion_goals.map((goal) => goal.conversion_goal_name)
                return generateUniqueName(baseName, existingNames)
            },
        ],
        nativeSourcesHierarchyStatus: [
            (s) => [s.validNativeSources],
            (validNativeSources: NativeSource[]): NativeSourceHierarchyStatus[] =>
                // Mirrors the backend `supports_level(AD_GROUP/AD)` check: a level is
                // supported only when both its entity + stats schemas sync. `*Unsupported`
                // flags sources whose schema config doesn't define the slots at all.
                validNativeSources.map(({ source }): NativeSourceHierarchyStatus => {
                    const sourceType = source.source_type as NativeMarketingSource
                    const hierarchy = NATIVE_SOURCE_HIERARCHY_SCHEMA_NAMES[sourceType] ?? {}

                    const isSyncing = (schemaName: string): boolean =>
                        findSchemaByFieldName(source.schemas, schemaName, source.source_type)?.should_sync ?? false

                    // `new Set` dedupes the unified-report case (Bing names entity + stats the same).
                    const levelStatus = (
                        entity?: string,
                        stats?: string
                    ): { supported: boolean; missing: string[]; unsupported: boolean } => {
                        if (!entity || !stats) {
                            return { supported: false, missing: [], unsupported: true }
                        }
                        const missing = [...new Set([entity, stats])].filter((schema) => !isSyncing(schema))
                        return { supported: missing.length === 0, missing, unsupported: false }
                    }

                    const adGroup = levelStatus(hierarchy.adset, hierarchy.adsetStats)
                    const ad = levelStatus(hierarchy.ad, hierarchy.adStats)

                    return {
                        sourceId: source.id,
                        sourceType,
                        supportsAdGroup: adGroup.supported,
                        supportsAd: ad.supported,
                        missingForAdGroup: adGroup.missing,
                        missingForAd: ad.missing,
                        adGroupUnsupported: adGroup.unsupported,
                        adUnsupported: ad.unsupported,
                    }
                }),
        ],
        loading: [
            (s) => [s.dataWarehouseSourcesLoading],
            (dataWarehouseSourcesLoading: boolean) => dataWarehouseSourcesLoading,
        ],
        // `loading` is also true while sources refresh in the background (window focus, sync
        // polling). Views that would unmount their content on `loading` should gate on this
        // instead, so only the first load shows a placeholder and refreshes keep the data in place.
        sourcesInitialLoading: [
            (s) => [s.dataWarehouseSourcesLoading, s.dataWarehouseSources],
            (
                dataWarehouseSourcesLoading: boolean,
                dataWarehouseSources: PaginatedResponse<ExternalDataSource> | null
            ): boolean => dataWarehouseSourcesLoading && !dataWarehouseSources,
        ],
        allAvailableSources: [
            (s) => [s.validExternalTables, s.validNativeSources],
            (validExternalTables: ExternalTable[], validNativeSources: NativeSource[]) => {
                const sources: Array<{ id: string; name: string; type: string; source_type: string; prefix?: string }> =
                    []

                validNativeSources.forEach((nativeSource) => {
                    sources.push({
                        id: nativeSource.source.id,
                        name: nativeSource.source.source_type,
                        type: 'native',
                        source_type: nativeSource.source.source_type,
                        prefix: nativeSource.source.prefix ?? undefined,
                    })
                })

                validExternalTables.forEach((table) => {
                    sources.push({
                        id: table.source_map_id,
                        name: table.schema_name,
                        type: table.external_type,
                        source_type: table.source_type,
                        prefix: table.source_prefix,
                    })
                })

                return sources
            },
        ],
        sourceValidationErrors: [
            (s) => [s.sourceValidation],
            (sourceValidation: SourceValidationApi): SourceValidationApi['errors_by_source'] =>
                sourceValidation.errors_by_source,
        ],
        allAvailableSourcesWithStatus: [
            (s) => [s.allExternalTablesWithStatus],
            (tables: (ExternalTable & { status: SourceStatus; statusMessage: string; isNativeSource?: boolean })[]) =>
                tables
                    .filter((table) => table.isNativeSource || table.source_map !== null)
                    .map((table) => ({
                        id: table.source_map_id,
                        name: table.schema_name,
                        type: table.isNativeSource ? 'native' : table.external_type,
                        source_type: table.source_type,
                        prefix: table.source_prefix || undefined,
                        status: table.status,
                        statusMessage: table.statusMessage,
                    })),
        ],
        hasNoConfiguredSources: [
            (s) => [s.validExternalTables, s.validNativeSources, s.loading, s.marketingDataWarehouseTables],
            (
                validExternalTables: ExternalTable[],
                validNativeSources: NativeSource[],
                loading: boolean,
                marketingDataWarehouseTables: DatabaseSchemaDataWarehouseTable[] | null
            ): boolean => {
                // Don't show error banner while data is loading or if tables haven't been fetched yet
                if (loading || marketingDataWarehouseTables === null) {
                    return false
                }
                return validExternalTables.length === 0 && validNativeSources.length === 0
            },
        ],
        hasSyncedMarketingSources: [
            (s) => [s.validExternalTables, s.validNativeSources],
            (externalTables: ExternalTable[], nativeSources: NativeSource[]): boolean =>
                externalTables.some(
                    (table) =>
                        table.external_type === DataWarehouseSettingsTab.SelfManaged ||
                        table.schema_status === ExternalDataSchemaStatus.Completed
                ) ||
                nativeSources.some(({ source }) => {
                    const requiredFields =
                        NEEDED_FIELDS_FOR_NATIVE_MARKETING_ANALYTICS[source.source_type as NativeMarketingSource]
                    return requiredFields.every((fieldName) => {
                        const schema = findSchemaByFieldName(source.schemas, fieldName, source.source_type)
                        return schema?.should_sync && !!schema.last_synced_at
                    })
                }),
        ],
        hasSources: [
            (s) => [s.validExternalTables, s.validNativeSources],
            (validExternalTables: ExternalTable[], validNativeSources: NativeSource[]): boolean =>
                validExternalTables.length > 0 || validNativeSources.length > 0,
        ],
        allExternalTablesWithStatus: [
            (s) => [s.externalTables, s.nativeSources, s.sourceValidationErrors],
            (
                externalTables: ExternalTable[],
                nativeSources: ExternalDataSource[],
                validationErrors: SourceValidationApi['errors_by_source']
            ) => {
                // Filter out tables that belong to native sources (to avoid duplicates)
                // Only include BigQuery, self-managed, and other non-native sources
                // For example a native source could have multiple external tables.
                const nonNativeTables = externalTables.filter(
                    (table) => !VALID_NATIVE_MARKETING_SOURCES.includes(table.source_type as NativeMarketingSource)
                )

                // Get all non-native external tables with status
                const externalTablesWithStatus = nonNativeTables.map((table) => {
                    const status = getSourceStatus(
                        {
                            id: table.source_map_id,
                            name: table.schema_name,
                            type: table.external_type,
                            prefix: table.source_prefix,
                        },
                        [],
                        nonNativeTables,
                        validationErrors
                    )
                    return {
                        ...table,
                        status: status.status,
                        statusMessage: status.message,
                    }
                })

                // Get all native sources with status and convert to ExternalTable format
                const nativeSourcesAsExternalTables = nativeSources.map((source) => {
                    const status = getSourceStatus(
                        { id: source.id, name: source.source_type, type: 'native', prefix: source.prefix ?? undefined },
                        nativeSources,
                        [],
                        validationErrors
                    )

                    // Convert native source to ExternalTable format for unified handling
                    return {
                        ...source,
                        name: source.prefix || source.source_type,
                        source_type: source.source_type,
                        id: source.id,
                        source_map_id: source.id,
                        source_prefix: source.prefix || '',
                        columns: [],
                        url_pattern: '',
                        sourceUrl: '',
                        external_type: 'native' as any,
                        source_map: null,
                        schema_name: source.source_type,
                        dw_source_type: source.source_type,
                        status: status.status,
                        statusMessage: status.message,
                        isNativeSource: true,
                    } as ExternalTable & { status: SourceStatus; statusMessage: string; isNativeSource?: boolean }
                })

                const result = [...nativeSourcesAsExternalTables, ...externalTablesWithStatus]
                return result
            },
        ],
        marketingDataWarehouseSeries: [
            (s) => [
                s.validExternalTables,
                s.baseCurrency,
                s.validNativeSources,
                s.tileColumnSelection,
                s.integrationFilter,
            ],
            (
                validExternalTables: ExternalTable[],
                baseCurrency: CurrencyCode,
                validNativeSources: NativeSource[],
                tileColumnSelection: validColumnsForTiles,
                integrationFilter: IntegrationFilter
            ): { sourceId: string; node: DataWarehouseNode }[] => {
                const selectedIds = integrationFilter.integrationSourceIds || []
                const hasFilter = selectedIds.length > 0

                const filteredExternalTables = hasFilter
                    ? validExternalTables.filter((table) => selectedIds.includes(table.source_map_id))
                    : validExternalTables

                const filteredNativeSources = hasFilter
                    ? validNativeSources.filter((source) => selectedIds.includes(source.source.id))
                    : validNativeSources

                // Chart tooltips read the series name, and the metric is already in the chart title,
                // so name each line after its platform instead of its warehouse table.
                const platformCounts = new Map<string, number>()
                for (const source of filteredNativeSources) {
                    platformCounts.set(
                        source.source.source_type,
                        (platformCounts.get(source.source.source_type) ?? 0) + 1
                    )
                }
                const nonNativeNodeList = filteredExternalTables.flatMap((table) => {
                    const node = externalAdsCostTile(table, baseCurrency, tileColumnSelection)
                    return node
                        ? [{ sourceId: table.source_map_id, node: { ...node, custom_name: table.schema_name } }]
                        : []
                })
                const nativeNodeList = filteredNativeSources.flatMap((source) => {
                    const node = MarketingDashboardMapper(source, tileColumnSelection, baseCurrency)
                    const platform = nativeSourceDisplayLabel(source.source.source_type)
                    const label =
                        (platformCounts.get(source.source.source_type) ?? 0) > 1 && source.source.prefix
                            ? `${platform} (${source.source.prefix})`
                            : platform
                    return node ? [{ sourceId: source.source.id, node: { ...node, custom_name: label } }] : []
                })
                return [...nativeNodeList, ...nonNativeNodeList]
            },
        ],
        createMarketingDataWarehouseNodes: [
            (s) => [s.marketingDataWarehouseSeries],
            (series: { sourceId: string; node: DataWarehouseNode }[]): DataWarehouseNode[] =>
                series.map(({ node }) => node),
        ],
        marketingChartSourceIds: [
            (s) => [s.marketingDataWarehouseSeries],
            (series: { sourceId: string; node: DataWarehouseNode }[]): string[] =>
                series.map(({ sourceId }) => sourceId),
        ],
        shouldFilterTestAccounts: [
            (s) => [s.filter_test_accounts],
            (filter_test_accounts: boolean): boolean => filter_test_accounts,
        ],
        overviewQuery: [
            (s) => [
                s.dateFilter,
                s.compareFilter,
                s.draftConversionGoal,
                s.integrationFilter,
                s.shouldFilterTestAccounts,
            ],
            (
                dateFilter: {
                    dateFrom: string | null
                    dateTo: string | null
                    interval: IntervalType
                },
                compareFilter: CompareFilter,
                draftConversionGoal: ConversionGoalFilter | null,
                integrationFilter: IntegrationFilter,
                shouldFilterTestAccounts: boolean
            ): MarketingAnalyticsAggregatedQuery => ({
                kind: NodeKind.MarketingAnalyticsAggregatedQuery,
                dateRange: {
                    date_from: dateFilter.dateFrom,
                    date_to: dateFilter.dateTo,
                },
                compareFilter,
                properties: [],
                filterTestAccounts: shouldFilterTestAccounts,
                draftConversionGoal: draftConversionGoal || undefined,
                integrationFilter,
            }),
        ],
    }),
    actionToUrl(({ values }) => {
        const buildCurrentUrl = (): [string, string] => {
            const searchParams = new URLSearchParams()
            const currentSearchParams = new URLSearchParams(router.values.location.search)
            for (const key of ['select', 'order_column', 'order_direction', 'pinned_columns']) {
                const value = currentSearchParams.get(key)
                if (value !== null) {
                    searchParams.set(key, value)
                }
            }

            // Tab
            if (values.activeTab && values.activeTab !== MarketingAnalyticsTab.DASHBOARD) {
                searchParams.set('tab', values.activeTab)
            }

            // Section is meaningless outside Setup, and the default is implied.
            if (values.activeTab === MarketingAnalyticsTab.SETUP && values.setupSection !== DEFAULT_SETUP_SECTION) {
                searchParams.set('section', values.setupSection)
            }

            // Date filters
            if (values.dateFilter.dateFrom) {
                searchParams.set('date_from', values.dateFilter.dateFrom)
            }
            searchParams.set('date_to', values.dateFilter.dateTo ?? '')
            if (values.dateFilter.interval) {
                searchParams.set('interval', values.dateFilter.interval)
            }

            // Compare filter
            if (values.compareFilter?.compare !== undefined) {
                searchParams.set('compare', values.compareFilter.compare ? 'true' : 'false')
            }
            if (values.compareFilter?.compare_to) {
                searchParams.set('compare_to', values.compareFilter.compare_to)
            }

            // Integration filter
            if (values.integrationFilter?.integrationSourceIds?.length) {
                searchParams.set('integration_sources', values.integrationFilter.integrationSourceIds.join(','))
            }
            // Only the cleared state travels: absent means included, which is the default.
            if (values.integrationFilter?.includeNonIntegrated === false) {
                searchParams.set('include_non_integrated', 'false')
            }

            // Chart display type
            if (values.chartDisplayType) {
                searchParams.set('chart_display_type', values.chartDisplayType)
            }

            // Tile column selection
            if (values.tileColumnSelection) {
                searchParams.set('tile_column', values.tileColumnSelection)
            }

            // Drill-down level
            if (values.drillDownLevel && values.drillDownLevel !== MarketingAnalyticsDrillDownLevel.Campaign) {
                searchParams.set('drill_down_level', values.drillDownLevel)
            }

            return [router.values.location.pathname, searchParams.toString()]
        }

        return {
            setActiveTab: buildCurrentUrl,
            setSetupSection: buildCurrentUrl,
            setDates: buildCurrentUrl,
            setDateInterval: buildCurrentUrl,
            setDatesAndInterval: buildCurrentUrl,
            setCompareFilter: buildCurrentUrl,
            setIntegrationFilter: buildCurrentUrl,
            setChartDisplayType: buildCurrentUrl,
            setTileColumnSelection: buildCurrentUrl,
            setDrillDownLevel: buildCurrentUrl,
            // Note: syncFromUrl is NOT mapped here - it's only for receiving URL changes
        }
    }),
    listeners(({ actions, values, cache }) => {
        const trackDashboardInteraction = (): void => {
            // Only track after initialization to avoid tracking initial render/setup
            if (!values.initialized) {
                return
            }
            actions.addProductIntent({
                product_type: ProductKey.MARKETING_ANALYTICS,
                intent_context: ProductIntentContext.MARKETING_ANALYTICS_DASHBOARD_INTERACTION,
            })
        }

        return {
            openSetup: ({ section, entryPoint }) => {
                actions.setSetupEntryPoint(entryPoint)
                posthog.capture('marketing analytics dashboard setup opened', { entry_point: entryPoint, section })
                actions.setSetupSection(section)
                actions.setActiveTab(MarketingAnalyticsTab.SETUP)
            },
            setActiveTab: ({ tab }) => {
                if (tab !== MarketingAnalyticsTab.SETUP && values.setupEntryPoint) {
                    actions.setSetupEntryPoint(null)
                }
            },
            reportDashboardSectionViewed: ({ section, configured }) => {
                posthog.capture('marketing analytics dashboard section viewed', {
                    section,
                    customer_goal_configured: configured.customerGoal,
                    revenue_goal_configured: configured.revenueGoal,
                })
            },
            reportDashboardControlUsed: ({ section, control, value }) => {
                posthog.capture('marketing analytics dashboard control used', { section, control, value })
            },
            reportRecommendationsShown: ({ properties }) => {
                posthog.capture('marketing analytics recommendations shown', properties)
            },
            reportRecommendationsOpened: ({ entryPoint, recommendationCount }) => {
                posthog.capture('marketing analytics recommendations opened', {
                    entry_point: entryPoint,
                    recommendation_count: recommendationCount,
                })
            },
            reportRecommendationsIntroDismissed: () => {
                posthog.capture('marketing analytics recommendations intro dismissed')
            },
            reportRecommendationsRuleSelected: ({ rule, ruleRecommendationCount }) => {
                posthog.capture('marketing analytics recommendations rule selected', {
                    rule,
                    rule_recommendation_count: ruleRecommendationCount,
                })
            },
            reportRecommendationsClosed: ({ rule }) => {
                posthog.capture('marketing analytics recommendations closed', { rule })
            },
            reportRecommendationResolved: ({ rule, level, resolution }) => {
                posthog.capture('marketing analytics recommendation resolved', { rule, level, resolution })
            },
            reportRecommendationRestored: ({ rule, level, resolution }) => {
                posthog.capture('marketing analytics recommendation restored', { rule, level, resolution })
            },
            reportRecommendationsActionClicked: ({ action, location, rule }) => {
                posthog.capture('marketing analytics recommendations action clicked', { action, location, rule })
            },
            reportRecommendationsConversionSourceChanged: ({ source, goalCount }) => {
                // pinned: analytics event name — renaming breaks the conversion source adoption insight
                posthog.capture('marketing analytics recommendations conversion source changed', {
                    source,
                    goal_count: goalCount,
                })
            },
            reportTabSelected: ({ tab, previousTab, searchNewTagVisible }) => {
                // LemonTabs calls onChange when the open tab is clicked again.
                if (tab === previousTab) {
                    return
                }
                posthog.capture('marketing analytics dashboard tab selected', {
                    tab,
                    previous_tab: previousTab,
                    search_new_tag_visible: searchNewTagVisible,
                })
            },
            reportSearchNewTagShown: () => {
                posthog.capture('marketing analytics search tab new tag shown')
            },
            // Track dashboard interactions for filters and chart controls
            setDates: trackDashboardInteraction,
            setDateInterval: trackDashboardInteraction,
            setCompareFilter: trackDashboardInteraction,
            setIntegrationFilter: trackDashboardInteraction,
            setChartDisplayType: trackDashboardInteraction,
            setChartBreakdown: trackDashboardInteraction,
            setTileColumnSelection: trackDashboardInteraction,
            setDrillDownLevel: trackDashboardInteraction,
            reloadAll: [trackDashboardInteraction, () => actions.loadSourceValidation()],
            applyConversionGoal: [
                () => {
                    const goal = {
                        ...values.conversionGoalInput,
                        conversion_goal_name: values.uniqueConversionGoalName,
                    }
                    actions.setDraftConversionGoal(goal)
                    actions.setConversionGoalInput(goal)
                    actions.hideConversionGoalModal()
                },
                trackDashboardInteraction,
            ],
            saveConversionGoal: [
                () => {
                    // First save the draft goal to the conversion_goals list
                    if (values.draftConversionGoal) {
                        actions.addOrUpdateConversionGoal(values.draftConversionGoal)
                    }
                    // Then clear the draft and input state (resets UI)
                    actions.setDraftConversionGoal(null)
                    actions.setConversionGoalInput({
                        ...defaultConversionGoalFilter,
                        conversion_goal_id: uuid(),
                        conversion_goal_name: '',
                    })
                    actions.hideConversionGoalModal()
                },
                trackDashboardInteraction,
            ],
            clearConversionGoal: [
                () => {
                    actions.setDraftConversionGoal(null)
                    actions.setConversionGoalInput({
                        ...defaultConversionGoalFilter,
                        conversion_goal_id: uuid(),
                        conversion_goal_name: '',
                    })
                    actions.hideConversionGoalModal()
                },
                trackDashboardInteraction,
            ],
            loadConversionGoal: ({ goal }) => {
                // Generate new ID so changes are always detected when applying
                actions.setConversionGoalInput({
                    ...goal,
                    conversion_goal_id: uuid(),
                })
            },
            loadSourcesSuccess: () => {
                // Clean up integrationFilter if it contains IDs of sources that no longer exist
                const currentFilter = values.integrationFilter
                if (currentFilter.integrationSourceIds && currentFilter.integrationSourceIds.length > 0) {
                    const availableSourceIds = [
                        ...values.allAvailableSources.map((s) => s.id),
                        ...(values.dataWarehouseSources?.results ?? [])
                            .filter((source) => source.source_type === 'GoogleSearchConsole')
                            .map((source) => source.id),
                    ]
                    const validFilterIds = currentFilter.integrationSourceIds.filter((id) =>
                        availableSourceIds.includes(id)
                    )

                    if (validFilterIds.length !== currentFilter.integrationSourceIds.length) {
                        actions.setIntegrationFilter({ ...currentFilter, integrationSourceIds: validFilterIds })
                    }
                }

                const sourceConfigurationKey = JSON.stringify(
                    (values.dataWarehouseSources?.results ?? []).map((source) => [
                        source.id,
                        source.source_type,
                        source.prefix,
                        source.schemas.map((schema) => [
                            schema.id,
                            schema.name,
                            schema.should_sync,
                            !!schema.last_synced_at,
                            schema.table?.name,
                            schema.table?.hogql_name,
                        ]),
                    ])
                )
                const sourceSyncKey = JSON.stringify(
                    (values.dataWarehouseSources?.results ?? []).map((source) => [
                        source.id,
                        source.status,
                        source.schemas.map((schema) => [schema.id, schema.last_synced_at]),
                    ])
                )
                // Health polling must not force every dashboard query while only sync status changes.
                if (cache.sourceConfigurationKey !== sourceConfigurationKey) {
                    cache.sourceConfigurationKey = sourceConfigurationKey
                    actions.loadDatabase()
                    actions.loadSourceValidation()
                } else if (cache.sourceSyncKey !== sourceSyncKey) {
                    actions.loadDatabase()
                    actions.loadSourceValidation()
                }
                cache.sourceSyncKey = sourceSyncKey

                // Mark as initialized after initial data load to enable interaction tracking
                if (!values.initialized) {
                    actions.setInitialized()
                }
            },
        }
    }),
    beforeUnmount(({ actions }) => {
        actions.setSetupEntryPoint(null)
    }),
    afterMount(({ actions }) => {
        // Read URL params on initial mount (one-time sync from URL)
        const searchParams = new URLSearchParams(router.values.location.search)
        const params: Parameters<typeof actions.syncFromUrl>[0] = {}

        // Links and stored return URLs from before the Search tab still say "ad-performance".
        const rawTab =
            searchParams.get('tab') === 'ad-performance'
                ? MarketingAnalyticsTab.SEARCH_PERFORMANCE
                : searchParams.get('tab')

        const section = searchParams.get('section') as SetupSection | null
        if (section && Object.values(SetupSection).includes(section)) {
            actions.setSetupSection(section)
        }

        const dateFrom = searchParams.get('date_from')
        if (dateFrom) {
            params.dateFrom = dateFrom
        }
        // Web analytics writes an open-ended range as an empty `date_to`, which must clear a saved end date.
        const dateTo = searchParams.get('date_to')
        if (dateTo !== null) {
            params.dateTo = dateTo || null
        }
        const interval = searchParams.get('interval') as IntervalType | null
        if (interval) {
            params.interval = interval
        }
        const compare = searchParams.get('compare')
        if (compare !== null) {
            params.compare = compare === 'true'
        }
        const compareTo = searchParams.get('compare_to')
        if (compareTo) {
            params.compare_to = compareTo
        }
        const integrationSources = searchParams.get('integration_sources')
        if (integrationSources) {
            params.integrationSourceIds = integrationSources.split(',').filter(Boolean)
        }
        if (searchParams.get('include_non_integrated') === 'false') {
            params.includeNonIntegrated = false
        }
        const chartDisplayType = searchParams.get('chart_display_type') as ChartDisplayType | null
        if (chartDisplayType && Object.values(ChartDisplayType).includes(chartDisplayType)) {
            params.chartDisplayType = chartDisplayType
        }
        const tileColumn = searchParams.get('tile_column')
        if (tileColumn) {
            params.tileColumnSelection = tileColumn
        }
        const drillDownLevel = searchParams.get('drill_down_level') as MarketingAnalyticsDrillDownLevel | null
        if (drillDownLevel && Object.values(MarketingAnalyticsDrillDownLevel).includes(drillDownLevel)) {
            params.drillDownLevel = drillDownLevel
        }

        // Apply URL params if any were found
        if (Object.keys(params).length > 0) {
            actions.syncFromUrl(params)
        }

        if (rawTab && Object.values(MarketingAnalyticsTab).includes(rawTab as MarketingAnalyticsTab)) {
            actions.setActiveTab(rawTab as MarketingAnalyticsTab)
        }

        actions.loadSources()
        actions.loadDatabase()
    }),
])
