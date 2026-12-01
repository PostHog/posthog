import { LemonField } from 'lib/lemon-ui/LemonField'

import { CyclotronJobFiltersType, FilterLogicalOperator, UniversalFiltersGroup } from '~/types'

import { DropRuleFilterEditor } from 'products/logs/frontend/components/LogsSampling/DropRuleFilterEditor'

const EMPTY_FILTER_GROUP: UniversalFiltersGroup = { type: FilterLogicalOperator.And, values: [] }

// Stored wrapped (`{type, values: [innerGroup]}`) like other logs filter groups. Only a single-group envelope is
// unwrapped, so API-written roots with several groups keep every group when edited.
function unwrapFilterGroup(stored: UniversalFiltersGroup | undefined): UniversalFiltersGroup {
    if (!stored || !Array.isArray(stored.values)) {
        return EMPTY_FILTER_GROUP
    }
    const inner = stored.values[0] as UniversalFiltersGroup | undefined
    return stored.values.length === 1 && inner && Array.isArray(inner.values) ? inner : stored
}

export function HogFunctionLogFilters(): JSX.Element {
    return (
        <div className="deprecated-space-y-2 rounded border p-3 bg-surface-primary">
            <LemonField
                name="filters"
                label="Filters"
                info="Only log records that match these filters are transformed. Other records pass through unchanged."
            >
                {({ value, onChange }) => {
                    const filters = (value ?? {}) as CyclotronJobFiltersType
                    return (
                        <>
                            <p className="mb-0 text-sm text-secondary">Leave empty to transform every log record.</p>
                            <DropRuleFilterEditor
                                logicKey="hog-function-log-filters"
                                filterGroup={unwrapFilterGroup(filters.filter_group)}
                                onChange={(group) =>
                                    onChange({
                                        ...filters,
                                        filter_group: {
                                            type: FilterLogicalOperator.And,
                                            // The API only accepts this exact shape as "no filters".
                                            values: [group.values.length ? group : EMPTY_FILTER_GROUP] as never,
                                        },
                                    })
                                }
                            />
                        </>
                    )
                }}
            </LemonField>
        </div>
    )
}
