import { AnalyticsMetricCard } from 'lib/components/AnalyticsMetricCard/AnalyticsMetricCard'

export interface DefinitionQueryCountCardProps {
    queryCount: number | null
    loading: boolean
    failed: boolean
}

export function DefinitionQueryCountCard({ queryCount, loading, failed }: DefinitionQueryCountCardProps): JSX.Element {
    return (
        <AnalyticsMetricCard
            className="flex-1 basis-60"
            dataAttr="definition-usage-queries"
            title="Queries"
            value={queryCount ?? undefined}
            formatValue={(value: number) => value.toLocaleString()}
            showChange={false}
            subtitle={queryCount === 0 ? 'Not queried in the last 30 days' : 'In the last 30 days'}
            loading={loading}
            error={failed ? "Couldn't load the query count. Refresh the page to try again." : undefined}
        />
    )
}
