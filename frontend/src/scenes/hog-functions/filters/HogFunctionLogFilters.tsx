import { LemonField } from 'lib/lemon-ui/LemonField'

import { CyclotronJobFiltersType, FilterLogicalOperator, UniversalFiltersGroup } from '~/types'

import { DropRuleFilterEditor } from 'products/logs/frontend/components/LogsSampling/DropRuleFilterEditor'

const EMPTY_FILTER_GROUP: UniversalFiltersGroup = { type: FilterLogicalOperator.And, values: [] }

// Only a single-group envelope is unwrapped, so API-written roots with several groups survive editing.
function unwrapFilterGroup(stored: UniversalFiltersGroup | undefined): UniversalFiltersGroup {
    if (!stored || !Array.isArray(stored.values)) {
        return EMPTY_FILTER_GROUP
    }
    const inner = stored.values[0] as UniversalFiltersGroup | undefined
    return stored.values.length === 1 && inner && Array.isArray(inner.values) ? inner : stored
}

// The API rejects empty groups, which the editor leaves behind when a group's last chip is removed.
export function pruneEmptyGroups(group: UniversalFiltersGroup): UniversalFiltersGroup {
    const values = group.values.flatMap((child) => {
        if (!('values' in child) || !Array.isArray(child.values)) {
            return [child]
        }
        const pruned = pruneEmptyGroups(child as UniversalFiltersGroup)
        return pruned.values.length ? [pruned] : []
    })
    return { ...group, values } as UniversalFiltersGroup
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
                                onChange={(group) => {
                                    const pruned = pruneEmptyGroups(group)
                                    onChange({
                                        ...filters,
                                        filter_group: {
                                            type: FilterLogicalOperator.And,
                                            values: [pruned.values.length ? pruned : EMPTY_FILTER_GROUP] as never,
                                        },
                                    })
                                }}
                            />
                        </>
                    )
                }}
            </LemonField>
        </div>
    )
}
