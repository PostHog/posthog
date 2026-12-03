import { useActions, useValues } from 'kea'

import { Button, Select, SelectContent, SelectItem, SelectTrigger, SelectValue, Text } from '@posthog/quill'

import { AiVisibilityDateFilter } from './AiVisibilityDateFilter'
import type { AiVisibilityFilter, AiVisibilityFilterTab } from './aiVisibilityFilters'
import { ContentAutopilotBrandedFilter } from './ContentAutopilotBrandedFilter'
import { ContentAutopilotDataFreshness } from './ContentAutopilotDataFreshness'
import { contentAutopilotFilterBarLogic, type FilterOption } from './contentAutopilotFilterBarLogic'
import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'

// A quill Select reads a null value as nothing chosen, so the "All …" option, whose value is null, gets a key of its own.
// Every real value takes a prefix, so no topic name can collide with that key.
const ALL = 'all'
const VALUE_PREFIX = 'value:'
const toKey = (value: string | null): string => (value === null ? ALL : `${VALUE_PREFIX}${value}`)
const fromKey = (key: string): string | null => (key === ALL ? null : key.slice(VALUE_PREFIX.length))

const FilterSelect = ({
    label,
    value,
    options,
    onChange,
    dataAttr,
}: {
    label: string
    value: string | null
    options: FilterOption[]
    onChange: (value: string | null) => void
    dataAttr: string
}): JSX.Element => (
    <Select<string> value={toKey(value)} onValueChange={(key) => key !== null && onChange(fromKey(key))}>
        <SelectTrigger aria-label={label} data-attr={dataAttr}>
            <SelectValue>
                {(key: string | null) => options.find((option) => toKey(option.value) === key)?.label}
            </SelectValue>
        </SelectTrigger>
        <SelectContent>
            {options.map((option) => (
                <SelectItem key={toKey(option.value)} value={toKey(option.value)}>
                    {option.label}
                </SelectItem>
            ))}
        </SelectContent>
    </Select>
)

export const ContentAutopilotFilterBar = ({
    tab,
    filters,
    showFreshness = true,
}: {
    tab: AiVisibilityFilterTab
    filters: readonly AiVisibilityFilter[]
    /** Off where the page shows when the data was updated elsewhere, such as the workspace tab row. */
    showFreshness?: boolean
}): JSX.Element => {
    const { engine } = useValues(contentAutopilotFiltersLogic)
    const { setEngine, setTopic } = useActions(contentAutopilotFiltersLogic)
    const { engineOptions, topicOptions, topicValue, promptTopicsError, promptTopicsLoading } =
        useValues(contentAutopilotFilterBarLogic)
    const { loadPromptTopics } = useActions(contentAutopilotFilterBarLogic)

    return (
        <div className="flex flex-wrap items-center gap-2" data-attr={`content-autopilot-${tab}-filters`}>
            {filters.includes('dateRange') ? <AiVisibilityDateFilter tab={tab} /> : null}
            {filters.includes('engine') ? (
                <FilterSelect
                    label="Engine"
                    value={engine}
                    options={engineOptions}
                    onChange={(value) => setEngine(value, tab)}
                    dataAttr={`content-autopilot-${tab}-engine-filter`}
                />
            ) : null}
            {filters.includes('topic') ? (
                promptTopicsError ? (
                    <span className="flex items-center gap-1">
                        <Text size="xs" render={<span className="m-0 text-destructive-foreground" />}>
                            Couldn't load topics.
                        </Text>
                        <Button
                            variant="outline"
                            size="sm"
                            onClick={loadPromptTopics}
                            loading={promptTopicsLoading}
                            data-attr={`content-autopilot-${tab}-topics-retry`}
                        >
                            Try again
                        </Button>
                    </span>
                ) : (
                    <FilterSelect
                        label="Topic"
                        value={topicValue}
                        options={topicOptions}
                        onChange={(value) => setTopic(value, tab)}
                        dataAttr={`content-autopilot-${tab}-topic-filter`}
                    />
                )
            ) : null}
            {filters.includes('branded') ? <ContentAutopilotBrandedFilter tab={tab} /> : null}
            {showFreshness ? <ContentAutopilotDataFreshness /> : null}
        </div>
    )
}
