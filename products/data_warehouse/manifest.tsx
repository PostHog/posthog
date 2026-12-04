import { FEATURE_FLAGS } from 'lib/constants'
import { urls } from 'scenes/urls'

import { ProductItemCategory, ProductKey } from '~/queries/schema/schema-general'
import { ActivityScope, ProductManifest } from '~/types'

import type { SchemaConfigurationSection, SchemaSceneTab } from './frontend/scenes/SchemaScene/SchemaScene'
import type { SourceSceneTab } from './frontend/scenes/SourceScene/SourceScene'

export const manifest: ProductManifest = {
    name: 'Data ops',
    activityDescribers: {
        [ActivityScope.DATA_WAREHOUSE_SAVED_QUERY]: () =>
            import('scenes/data-warehouse/saved_queries/activityDescriptions').then(
                (module) => module.dataWarehouseSavedQueryActivityDescriber
            ),
        [ActivityScope.EXTERNAL_DATA_SOURCE]: () =>
            import('./frontend/shared/components/activityDescriptions').then(
                (module) => module.externalDataSourceActivityDescriber
            ),
        [ActivityScope.EXTERNAL_DATA_SCHEMA]: () =>
            import('./frontend/shared/components/activityDescriptions').then(
                (module) => module.externalDataSourceActivityDescriber
            ),
    },
    scenes: {
        DataOps: {
            name: 'Data ops',
            import: () => import('./frontend/scenes/WarehouseDataOpsEntry/DataOpsEntryScene'),
            projectBased: true,
            activityScope: 'DataWarehouse',
            description: "Manage your organization's shared data warehouse.",
            iconType: 'data_warehouse',
            docsHref: 'https://posthog.com/docs/data-warehouse',
        },
        DataHealth: {
            name: 'Data health',
            import: () => import('./frontend/scenes/DataHealthScene/DataHealthScene'),
            projectBased: true,
            description: 'Syncs, materialized views, endpoints and destinations that need attention.',
            iconType: 'health',
        },
        SQLEditor: {
            projectBased: true,
            name: 'SQL editor',
            layout: 'app-raw-no-header',
            hideProjectNotice: true,
            description: 'Write and execute SQL queries against your data warehouse',
            docsHref: 'https://posthog.com/docs/sql',
        },
        Sources: {
            import: () => import('./frontend/scenes/SourcesScene/SourcesScene'),
            projectBased: true,
            name: 'Sources',
            description:
                'Import data into PostHog from external sources including webhooks, application connectors, and self-managed databases.',
            activityScope: ActivityScope.HOG_FUNCTION,
            iconType: 'data_pipeline',
        },
        DataWarehouseSource: {
            import: () => import('./frontend/scenes/SourceScene/SourceScene'),
            projectBased: true,
            name: 'Data warehouse source',
        },
        DataWarehouseSourceNew: {
            import: () => import('./frontend/scenes/NewSourceScene/NewSourceScene'),
            projectBased: true,
            name: 'New data warehouse source',
        },
        DataWarehouseSourceConnect: {
            import: () => import('./frontend/scenes/SourceConnectScene/SourceConnectScene'),
            projectBased: true,
            name: 'Connect data warehouse source',
            layout: 'plain',
        },
        DataWarehouseMigrationConnect: {
            import: () => import('./frontend/scenes/MigrationConnectScene/MigrationConnectScene'),
            projectBased: true,
            name: 'Import from Fivetran',
        },
        DataWarehouseSourceSchema: {
            import: () => import('./frontend/scenes/SchemaScene/SchemaScene'),
            projectBased: true,
            name: 'Data warehouse schema',
        },
        WarehouseDestinations: {
            import: () => import('./frontend/scenes/WarehouseDestinationsScene/WarehouseDestinationsScene'),
            projectBased: true,
            name: 'Warehouse destinations',
            description: 'Manage where your warehouse sources write the rows they sync.',
            iconType: 'data_warehouse',
        },
        WarehouseDestinationConnect: {
            import: () => import('./frontend/scenes/DestinationConnectScene/DestinationConnectScene'),
            projectBased: true,
            name: 'Connect warehouse destination',
        },
        Warehouse: {
            name: 'Warehouse',
            import: () => import('./frontend/scenes/WarehouseUpsellScene/WarehouseUpsellScene'),
            projectBased: true,
            description: 'Query your PostHog and source data with SQL in PostHog or from your own tools.',
            iconType: 'data_warehouse',
        },
        WarehouseOverview: {
            name: 'Overview',
            import: () => import('./frontend/scenes/WarehouseOverviewScene/WarehouseOverviewScene'),
            projectBased: true,
            description: 'See your warehouse spend, usage and pipeline health at a glance.',
            iconType: 'data_warehouse',
        },
        WarehouseUsage: {
            name: 'Usage',
            import: () => import('./frontend/scenes/WarehouseUsageScene/WarehouseUsageScene'),
            projectBased: true,
            description: "See what your organization's warehouse uses.",
            iconType: 'data_warehouse',
        },
        WarehouseQueries: {
            name: 'Queries',
            import: () => import('./frontend/scenes/WarehouseQueriesScene/WarehouseQueriesScene'),
            projectBased: true,
            description: "Review the queries that run on your organization's warehouse.",
            iconType: 'data_warehouse',
        },
        WarehouseStorage: {
            name: 'Storage',
            import: () => import('./frontend/scenes/WarehouseStorageScene/WarehouseStorageScene'),
            projectBased: true,
            description: "See how much data your organization's warehouse stores.",
            iconType: 'data_warehouse',
        },
        WarehousePostHogData: {
            name: 'PostHog data',
            import: () => import('./frontend/scenes/WarehousePipelineHealthScene/WarehousePostHogDataScene'),
            projectBased: true,
            description: 'Check that your events and persons are landing in your warehouse.',
            iconType: 'data_warehouse',
        },
        WarehouseSourceData: {
            name: 'Source data',
            import: () => import('./frontend/scenes/WarehousePipelineHealthScene/WarehouseSourceDataScene'),
            projectBased: true,
            description: 'Check that the tables your sources sync are landing in your warehouse.',
            iconType: 'data_warehouse',
        },
        WarehouseAccess: {
            name: 'Access',
            import: () => import('./frontend/scenes/WarehouseAccessScene/WarehouseAccessScene'),
            projectBased: true,
            description: 'See and manage the logins that connect tools to your warehouse.',
            iconType: 'data_warehouse',
        },
        WarehouseConnect: {
            name: 'Connect',
            import: () => import('./frontend/scenes/WarehouseConnectScene/WarehouseConnectScene'),
            projectBased: true,
            description: 'Connect the Trino CLI, Python, dbt, Metabase or Hex to your warehouse.',
            iconType: 'data_warehouse',
        },
        WarehouseSettings: {
            name: 'Settings',
            import: () => import('./frontend/scenes/WarehouseSettingsScene/WarehouseSettingsScene'),
            projectBased: true,
            description: "Set up, check and remove your organization's warehouse.",
            iconType: 'data_warehouse',
        },
    },
    routes: {
        // pinned: people bookmark these paths
        '/warehouse': ['Warehouse', 'warehouse'],
        '/warehouse/overview': ['WarehouseOverview', 'warehouseOverview'],
        '/warehouse/usage': ['WarehouseUsage', 'warehouseUsage'],
        '/warehouse/queries': ['WarehouseQueries', 'warehouseQueries'],
        '/warehouse/storage': ['WarehouseStorage', 'warehouseStorage'],
        '/warehouse/posthog-data': ['WarehousePostHogData', 'warehousePostHogData'],
        '/warehouse/source-data': ['WarehouseSourceData', 'warehouseSourceData'],
        '/warehouse/access': ['WarehouseAccess', 'warehouseAccess'],
        '/warehouse/connect': ['WarehouseConnect', 'warehouseConnect'],
        '/warehouse/settings': ['WarehouseSettings', 'warehouseSettings'],
        '/data-ops': ['DataOps', 'dataOps'],
        '/data-management/health': ['DataHealth', 'dataHealth'],
        '/data-management/sources': ['Sources', 'sources'],
        '/data-management/sources/:sourceId/schemas/:schemaId': [
            'DataWarehouseSourceSchema',
            'dataWarehouseSourceSchema',
        ],
        '/data-management/sources/:sourceId/schemas/:schemaId/:tab': [
            'DataWarehouseSourceSchema',
            'dataWarehouseSourceSchema',
        ],
        '/data-management/sources/:sourceId/schemas/:schemaId/configuration/:section': [
            'DataWarehouseSourceSchema',
            'dataWarehouseSourceSchema',
        ],
        '/data-management/warehouse-destinations': ['WarehouseDestinations', 'warehouseDestinations'],
        '/data-management/sources/:id/:tab': ['DataWarehouseSource', 'dataWarehouseSource'],
        '/data-warehouse/new-source': ['DataWarehouseSourceNew', 'dataWarehouseSourceNew'],
        '/data-warehouse/connect': ['DataWarehouseSourceConnect', 'dataWarehouseSourceConnect'],
        '/data-warehouse/connect/:kind': ['DataWarehouseSourceConnect', 'dataWarehouseSourceConnect'],
        '/data-warehouse/migrate/connect': ['DataWarehouseMigrationConnect', 'dataWarehouseMigrationConnect'],
        '/data-warehouse/connect-destination': ['WarehouseDestinationConnect', 'warehouseDestinationConnect'],
    },
    redirects: {
        // Switching projects while in the new-source wizard truncates the URL to bare
        // `/data-warehouse`, which otherwise 404s. Send it to the sources list instead.
        '/data-warehouse': () => urls.sources(),
        // `/data-warehouse/new` is a natural URL for "add a source" but was never a real route.
        // Redirect it to the new-source wizard rather than 404ing.
        '/data-warehouse/new': () => urls.dataWarehouseSourceNew(),
        // Listed before `/data-management/sources/:id`, which would otherwise read `new` as a source id.
        '/data-management/sources/new': () => urls.dataWarehouseSourceNew(),
        '/data-warehouse/sources': () => urls.sources(),
        '/data-warehouse/sources/:id': ({ id }) => urls.dataWarehouseSource(id, 'schemas'),
        '/data-warehouse/sources/:id/:tab': ({ id, tab }) => urls.dataWarehouseSource(id, tab as SourceSceneTab),
        // Every scene route under a source names a tab, so trimming one off a shared link or the
        // address bar lands on a path no route matches. Send it to the source's first tab.
        '/data-management/sources/:id': ({ id }) => urls.dataWarehouseSource(id, 'schemas'),
    },
    urls: {
        warehouse: (): string => '/warehouse',
        warehouseOverview: (): string => '/warehouse/overview',
        warehouseUsage: (): string => '/warehouse/usage',
        warehouseQueries: (): string => '/warehouse/queries',
        warehouseStorage: (): string => '/warehouse/storage',
        warehousePostHogData: (): string => '/warehouse/posthog-data',
        warehouseSourceData: (): string => '/warehouse/source-data',
        warehouseAccess: (): string => '/warehouse/access',
        warehouseConnect: (): string => '/warehouse/connect',
        warehouseSettings: (): string => '/warehouse/settings',
        dataOps: (tab?: string): string => {
            const params = new URLSearchParams()
            if (tab) {
                params.set('tab', tab)
            }
            const query = params.toString()
            return query ? `/data-ops?${query}` : '/data-ops'
        },
        dataHealth: (): string => '/data-management/health',
        sources: (): string => '/data-management/sources',
        dataWarehouseSource: (id: string, tab?: SourceSceneTab): string =>
            `/data-management/sources/${id}/${tab ?? 'schemas'}`,
        dataWarehouseSourceSchema: (
            sourceId: string,
            schemaId: string,
            tab?: SchemaSceneTab,
            section?: SchemaConfigurationSection
        ): string => {
            const base = `/data-management/sources/${sourceId}/schemas/${schemaId}`
            if (tab === 'configuration' && section) {
                return `${base}/configuration/${section}`
            }
            return tab ? `${base}/${tab}` : base
        },
        dataWarehouseSourceNew: (
            kind?: string,
            returnUrl?: string,
            returnLabel?: string,
            accessMethod?: 'warehouse' | 'direct',
            entryPoint?: string
        ): string => {
            const params = new URLSearchParams()
            if (kind) {
                params.set('kind', kind)
            }
            if (returnUrl) {
                params.set('returnUrl', returnUrl)
            }
            if (returnLabel) {
                params.set('returnLabel', returnLabel)
            }
            if (accessMethod) {
                params.set('access_method', accessMethod)
            }
            if (entryPoint) {
                params.set('entry_point', entryPoint)
            }
            const queryString = params.toString()
            return `/data-warehouse/new-source${queryString ? `?${queryString}` : ''}`
        },
        warehouseDestinations: (): string => '/data-management/warehouse-destinations',
        warehouseDestination: (id: string): string =>
            `/data-management/warehouse-destinations?destination=${encodeURIComponent(id)}`,
        // pinned: the connect_link API hands out these paths, so links from agents depend on them.
        dataWarehouseSourceConnect: (kind?: string): string =>
            `/data-warehouse/connect${kind ? `/${encodeURIComponent(kind)}` : ''}`,
        dataWarehouseMigrationConnect: (): string => '/data-warehouse/migrate/connect',
        warehouseDestinationConnect: (kind?: string): string =>
            `/data-warehouse/connect-destination${kind ? `?kind=${encodeURIComponent(kind)}` : ''}`,
    },
    treeItemsProducts: [
        {
            path: 'SQL editor',
            intents: [ProductKey.DATA_WAREHOUSE_SAVED_QUERY, ProductKey.DATA_WAREHOUSE],
            category: ProductItemCategory.DATA,
            type: 'sql',
            iconType: 'sql_editor',
            iconColor: ['var(--color-product-data-warehouse-light)', 'var(--color-product-data-warehouse-dark)'],
            href: urls.sqlEditor(),
            searchKeywords: ['sql', 'hogql', 'hogsql', 'query editor'],
            sceneKey: 'SQLEditor',
            sceneKeys: ['SQLEditor'],
        },
        {
            path: 'Data warehouse',
            displayLabel: 'Data ops',
            intents: [ProductKey.DATA_WAREHOUSE, ProductKey.DATA_WAREHOUSE_SAVED_QUERY],
            category: ProductItemCategory.UNRELEASED,
            href: urls.dataOps(),
            searchKeywords: ['managed warehouse', 'data lake', 'lakehouse'],
            searchTabs: [{ name: 'Monitoring', href: urls.dataOps('monitoring') }],
            flag: FEATURE_FLAGS.DATA_WAREHOUSE_SCENE,
            alternativeFlags: [FEATURE_FLAGS.MANAGED_TRINO_QUERY],
            hiddenWhenFlags: [FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE, FEATURE_FLAGS.DATA_AREA],
            iconType: 'data_warehouse',
            iconColor: ['var(--color-product-data-warehouse-light)', 'var(--color-product-data-warehouse-dark)'],
            sceneKey: 'DataOps',
            // Covers the data modeling scene keys too, so these rows stay highlighted on /models.
            // The generated list otherwise follows product membership and leaves them out.
            sceneKeys: [
                'DataOps',
                'NodeDetail',
                'SQLEditor',
                'Sources',
                'DataWarehouseSource',
                'DataWarehouseSourceNew',
                'DataWarehouseSourceConnect',
                'DataWarehouseMigrationConnect',
                'DataWarehouseSourceSchema',
                'WarehouseDestinations',
                'WarehouseDestinationConnect',
            ],
        },
    ],
    treeItemsMetadata: [
        {
            path: 'Data health',
            category: 'Unreleased',
            iconType: 'health',
            href: urls.dataHealth(),
            searchKeywords: ['failing syncs', 'pipeline health', 'mission control'],
            flag: FEATURE_FLAGS.DATA_HEALTH,
            sceneKey: 'DataHealth',
            sceneKeys: ['DataHealth'],
        },
        {
            path: `Sources`,
            category: 'CDP',
            type: 'hog_function/source',
            iconType: 'data_source',
            iconColor: ['var(--color-product-sources-light)', 'var(--color-product-sources-dark)'],
            href: urls.sources(),
            searchKeywords: [
                'data warehouse',
                'warehouse',
                'connectors',
                'import data',
                'external data',
                'inbound webhooks',
            ],
            sceneKey: 'Sources',
            sceneKeys: ['Sources'],
        },
        {
            path: 'Warehouse destinations',
            category: 'CDP',
            iconType: 'warehouse_destination',
            iconColor: [
                'var(--color-product-warehouse-destinations-light)',
                'var(--color-product-warehouse-destinations-dark)',
            ],
            href: urls.warehouseDestinations(),
            flag: FEATURE_FLAGS.WAREHOUSE_MULTI_DESTINATION,
            sceneKey: 'WarehouseDestinations',
            sceneKeys: ['WarehouseDestinations', 'WarehouseDestinationConnect'],
        },
        {
            path: 'Managed viewsets',
            category: 'Unreleased',
            iconType: 'managed_viewsets',
            iconColor: ['var(--color-product-managed-viewsets-light)', 'var(--color-product-managed-viewsets-dark)'],
            href: urls.dataWarehouseManagedViewsets(),
            flag: FEATURE_FLAGS.MANAGED_VIEWSETS,
            // Covers the data modeling scene keys too, so these rows stay highlighted on /models.
            // The generated list otherwise follows product membership and leaves them out.
            sceneKeys: [
                'DataOps',
                'NodeDetail',
                'SQLEditor',
                'Sources',
                'DataWarehouseSource',
                'DataWarehouseSourceNew',
                'DataWarehouseSourceConnect',
                'DataWarehouseMigrationConnect',
                'DataWarehouseSourceSchema',
                'WarehouseDestinations',
                'WarehouseDestinationConnect',
            ],
        },
    ],
}
