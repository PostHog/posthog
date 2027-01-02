import { useValues } from 'kea'

import { DataWarehouseMetrics } from 'products/data_warehouse/frontend/shared/components/metrics/DataWarehouseMetrics'

import { sourceSettingsLogic } from './sourceSettingsLogic'

export function MetricsTab({ id }: { id: string }): JSX.Element {
    const { source } = useValues(sourceSettingsLogic({ id, availableSources: {} }))
    const schemaIds = (source?.schemas ?? []).map((schema) => schema.id)

    return <DataWarehouseMetrics logicKey={`dwh-source-metrics-${id}`} sourceId={id} schemaIds={schemaIds} />
}
