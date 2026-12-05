import { useActions, useValues } from 'kea'
import { useEffect } from 'react'

import { Combobox, ComboboxContent, ComboboxEmpty, ComboboxInput, ComboboxItem, ComboboxList } from '@posthog/quill'

import type { HogGoalInsightApi, SourceCandidateApi } from './generated/api.schemas'
import { hogInsightSearchLogic } from './hogInsightSearchLogic'

function candidate(insight: HogGoalInsightApi): SourceCandidateApi {
    return { connection: 'posthog', kind: 'insight', key: insight.short_id, label: insight.name, detail: '' }
}

export function HogInsightPicker({
    project,
    id,
    value,
    invalid,
    onChange,
}: {
    project: number
    id: string
    value: HogGoalInsightApi | null
    invalid?: boolean
    onChange: (insight: HogGoalInsightApi | null) => void
}): JSX.Element {
    const logic = hogInsightSearchLogic({ project })
    const { insights, insightsLoading, insightsError, query } = useValues(logic)
    const { searchInsights } = useActions(logic)
    useEffect(() => {
        searchInsights('')
    }, [searchInsights])
    const empty = insightsLoading
        ? 'Searching saved insights'
        : (insightsError ?? (query.trim() ? 'No saved insights match.' : 'This project has no saved insights yet.'))
    return (
        <Combobox<SourceCandidateApi>
            items={insights ?? []}
            filter={null}
            value={value ? candidate(value) : null}
            onValueChange={(next) => onChange(next ? { short_id: next.key, name: next.label } : null)}
            onInputValueChange={(text, details) => {
                if (details.reason === 'input-change' || details.reason === 'input-clear') {
                    searchInsights(text)
                }
            }}
            itemToStringLabel={(item) => item.label}
            isItemEqualToValue={(item, selected) => item.key === selected.key}
        >
            <ComboboxInput
                id={id}
                placeholder="Search saved insights"
                aria-invalid={invalid ? true : undefined}
                showClear={!!value}
                data-attr="hogs-goal-insight-search"
            />
            <ComboboxContent>
                <ComboboxEmpty>{empty}</ComboboxEmpty>
                <ComboboxList>
                    {(item: SourceCandidateApi) => (
                        <ComboboxItem key={item.key} value={item}>
                            {item.label}
                        </ComboboxItem>
                    )}
                </ComboboxList>
            </ComboboxContent>
        </Combobox>
    )
}
