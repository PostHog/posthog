import { useActions, useValues } from 'kea'

import { LemonInput } from 'lib/lemon-ui/LemonInput'
import { LemonSegmentedButton, LemonSegmentedButtonOption } from 'lib/lemon-ui/LemonSegmentedButton'
import { LemonSelect, LemonSelectOptions } from 'lib/lemon-ui/LemonSelect'

import { SignalsAnomaliesSearchRetrieveInterval } from 'products/signals/frontend/generated/api.schemas'

import { AnomaliesDashboardPicker } from './AnomaliesDashboardPicker'
import { ANOMALIES_DATE_RANGES } from './anomaliesDateRanges'
import { VIEWED_BY_ME_DAYS, anomaliesTabLogic } from './anomaliesTabLogic'

const INTERVAL_OPTIONS: LemonSelectOptions<SignalsAnomaliesSearchRetrieveInterval | null> = [
    { value: null, label: 'All intervals' },
    { value: SignalsAnomaliesSearchRetrieveInterval.Hour, label: 'Hourly' },
    { value: SignalsAnomaliesSearchRetrieveInterval.Day, label: 'Daily' },
    { value: SignalsAnomaliesSearchRetrieveInterval.Week, label: 'Weekly' },
    { value: SignalsAnomaliesSearchRetrieveInterval.Month, label: 'Monthly' },
]

type ScopeOption = 'viewed' | 'project'

const SCOPE_OPTIONS: LemonSegmentedButtonOption<ScopeOption>[] = [
    {
        value: 'viewed',
        label: 'Viewed by me',
        tooltip: `Insights you opened in the last ${VIEWED_BY_ME_DAYS} days, and the insights on dashboards you opened in that time.`,
        'data-attr': 'anomalies-tab-scope-viewed',
    },
    {
        value: 'project',
        label: 'Whole project',
        tooltip: 'Every insight in this project.',
        'data-attr': 'anomalies-tab-scope-project',
    },
]

export function AnomaliesFilters(): JSX.Element {
    const { filters } = useValues(anomaliesTabLogic)
    const { setFilters } = useActions(anomaliesTabLogic)
    const scope: ScopeOption = filters.viewedWithinDays == null ? 'project' : 'viewed'

    return (
        <div className="flex flex-wrap items-center gap-2">
            <LemonInput
                type="search"
                size="small"
                placeholder="Search insights"
                value={filters.search}
                onChange={(search) => setFilters({ search })}
                className="w-60"
                data-attr="anomalies-tab-search"
            />
            <LemonSegmentedButton<ScopeOption>
                size="small"
                value={scope}
                options={SCOPE_OPTIONS}
                onChange={(next) => {
                    if (next !== scope) {
                        setFilters({ viewedWithinDays: next === 'project' ? null : VIEWED_BY_ME_DAYS })
                    }
                }}
            />
            <LemonSelect
                size="small"
                value={filters.dateFrom}
                options={ANOMALIES_DATE_RANGES.map(({ dateFrom, label }) => ({ value: dateFrom, label }))}
                onChange={(dateFrom) => setFilters({ dateFrom })}
                data-attr="anomalies-tab-date-range"
            />
            <LemonSelect<SignalsAnomaliesSearchRetrieveInterval | null>
                size="small"
                value={filters.interval}
                options={INTERVAL_OPTIONS}
                onChange={(interval) => setFilters({ interval })}
                data-attr="anomalies-tab-interval"
            />
            <AnomaliesDashboardPicker />
        </div>
    )
}
