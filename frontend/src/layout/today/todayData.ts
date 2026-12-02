import { FEATURE_FLAGS } from 'lib/constants'
import { featureFlagLogic } from 'lib/logic/featureFlagLogic'
import { urls } from 'scenes/urls'

import { FileSystemImport } from '~/queries/schema/schema-general'

import { TODAY_DATA_RECENT_TYPES } from './todayDataRecents'
import type { TodayPaneProductSpec, TodayProductPaneConfig } from './todayPaneProducts'

function dataPipelineSpecs(): TodayPaneProductSpec[] {
    return [
        // The new-source and connect pages live under /data-warehouse, apart from the Sources list.
        { href: urls.sources(), section: '/data-warehouse' },
        { href: urls.etlOverview() },
        { href: urls.transformations() },
        { href: urls.eventFiltering() },
        { href: urls.managedMigration() },
    ]
}

// The warehouse console pages are not in the product list, so each row carries its own entry and flag.
function warehouseConsolePage(
    path: string,
    href: string,
    sceneKey: string,
    // pinned: autocapture `data-attr` suffix, `data-sidebar-warehouse-<key>`.
    key: string
): TodayPaneProductSpec & { item: FileSystemImport } {
    return {
        href,
        key,
        item: { path, iconType: 'data_warehouse', href, flag: FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE, sceneKey },
    }
}

// Models moves to Definitions with the console, so the pane does not change without the flag.
// The pane builds its rows again when the flags change, so reading the flag here keeps Models to one row.
function isWarehouseConsoleOn(): boolean {
    return !!featureFlagLogic.findMounted()?.values.featureFlags[FEATURE_FLAGS.MANAGED_WAREHOUSE_CONSOLE]
}

function dataWarehouseSpecs(): TodayPaneProductSpec[] {
    return [
        { href: urls.dataOps() },
        ...(isWarehouseConsoleOn() ? [] : [{ href: urls.models() }]),
        { href: urls.dataWarehouseManagedViewsets() },
        warehouseConsolePage('Overview', urls.warehouseOverview(), 'WarehouseOverview', 'warehouse-overview'),
        warehouseConsolePage(
            'PostHog data',
            urls.warehousePostHogData(),
            'WarehousePostHogData',
            'warehouse-posthog-data'
        ),
        warehouseConsolePage('Source data', urls.warehouseSourceData(), 'WarehouseSourceData', 'warehouse-source-data'),
        warehouseConsolePage('Usage', urls.warehouseUsage(), 'WarehouseUsage', 'warehouse-usage'),
        warehouseConsolePage('Queries', urls.warehouseQueries(), 'WarehouseQueries', 'warehouse-queries'),
        warehouseConsolePage('Storage', urls.warehouseStorage(), 'WarehouseStorage', 'warehouse-storage'),
        warehouseConsolePage('Access', urls.warehouseAccess(), 'WarehouseAccess', 'warehouse-access'),
        warehouseConsolePage('Connect', urls.warehouseConnect(), 'WarehouseConnect', 'warehouse-connect'),
        {
            ...warehouseConsolePage('Settings', urls.warehouseSettings(), 'WarehouseSettings', 'warehouse-settings'),
            // The upsell page at /warehouse sends people to setup, so it opens the Data pane with this row active.
            section: urls.warehouse(),
        },
    ]
}

function dataDefinitionSpecs(): TodayPaneProductSpec[] {
    return [
        ...(isWarehouseConsoleOn() ? [{ href: urls.models() }] : []),
        { href: urls.dataCatalog() },
        { href: urls.eventDefinitions() },
        { href: urls.propertyDefinitions() },
        { href: urls.tagDefinitions() },
        { href: urls.schemaManagement() },
        { href: urls.coreEvents() },
        { href: urls.actions() },
        { href: urls.revenueSettings() },
        { href: urls.warehouseProperties() },
        { href: urls.variables() },
    ]
}

function dataOutgoingSpecs(): TodayPaneProductSpec[] {
    return [
        { href: urls.warehouseDestinations(), section: urls.warehouseDestinationConnect() },
        { href: urls.endpoints() },
    ]
}

function dataSetupSpecs(): TodayPaneProductSpec[] {
    return [{ href: urls.toolbarLaunch() }, { href: urls.wizardRuns() }]
}

export const DATA_PANE: TodayProductPaneConfig = {
    pane: 'data',
    label: 'Data',
    lead: { id: 'pipeline', rowDataAttr: 'data-sidebar-pipeline', specs: dataPipelineSpecs },
    sections: [
        { id: 'warehouse', label: 'Warehouse', rowDataAttr: 'data-sidebar-warehouse', specs: dataWarehouseSpecs },
        {
            id: 'definitions',
            label: 'Definitions',
            rowDataAttr: 'data-sidebar-definitions',
            specs: dataDefinitionSpecs,
        },
        { id: 'outgoing', label: 'Outgoing', rowDataAttr: 'data-sidebar-outgoing', specs: dataOutgoingSpecs },
        { id: 'setup', label: 'Setup', rowDataAttr: 'data-sidebar-setup', specs: dataSetupSpecs },
    ],
    recentTypes: TODAY_DATA_RECENT_TYPES,
}

/** An event or property definition. Insights link to these, so an open Analytics pane keeps them as a drill-in. */
export function isDefinitionDetailPath(path: string): boolean {
    return /^\/data-management\/(events|properties)\/[^/]+$/.test(path)
}
