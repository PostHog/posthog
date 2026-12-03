import { useActions, useValues } from 'kea'

import { Button, Text } from '@posthog/quill'

import { AiVisibilityDateFilter } from './AiVisibilityDateFilter'
import type { AiVisibilityFilter, AiVisibilityFilterTab } from './aiVisibilityFilters'
import { AiVisibilityFilterSelect } from './AiVisibilityFilterSelect'
import { ContentAutopilotBrandedFilter } from './ContentAutopilotBrandedFilter'
import { ContentAutopilotDataFreshness } from './ContentAutopilotDataFreshness'
import { contentAutopilotFilterBarLogic } from './contentAutopilotFilterBarLogic'
import { contentAutopilotFiltersLogic } from './contentAutopilotFiltersLogic'

export const ContentAutopilotFilterBar = ({
    tab,
    filters,
    showFreshness = true,
    children,
}: {
    tab: AiVisibilityFilterTab
    filters: readonly AiVisibilityFilter[]
    /** Off where the page shows when the data was updated elsewhere, such as the workspace tab row. */
    showFreshness?: boolean
    /** Filters only this tab has, shown after the shared ones. */
    children?: React.ReactNode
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
                <AiVisibilityFilterSelect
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
                    <AiVisibilityFilterSelect
                        label="Topic"
                        value={topicValue}
                        options={topicOptions}
                        onChange={(value) => setTopic(value, tab)}
                        dataAttr={`content-autopilot-${tab}-topic-filter`}
                    />
                )
            ) : null}
            {filters.includes('branded') ? <ContentAutopilotBrandedFilter tab={tab} /> : null}
            {children}
            {showFreshness ? <ContentAutopilotDataFreshness /> : null}
        </div>
    )
}
