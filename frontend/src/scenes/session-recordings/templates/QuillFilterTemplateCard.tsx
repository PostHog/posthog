import { useActions, useValues } from 'kea'

import { IconX } from '@posthog/icons'
import { Badge, Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Spinner, Text } from '@posthog/quill'

import { RecordingUniversalFilters, ReplayTemplateCategory, ReplayTemplateType } from '~/types'

import { QuillUniversalFilterChip } from '../playlist/QuillUniversalFilterChip'
import { ReplayTemplateUsedSource, sessionReplayTemplatesLogic } from './sessionRecordingTemplatesLogic'
import { SingleTemplateVariable } from './SingleTemplateVariable'

function MatchCount({
    template,
    category,
}: {
    template: ReplayTemplateType
    category: ReplayTemplateCategory
}): JSX.Element | null {
    const { matchCount, matchCountLoading, matchCountError, hasTemplateFilters } = useValues(
        sessionReplayTemplatesLogic({ template, category })
    )
    if (matchCountLoading) {
        return (
            <Text size="xs" variant="muted" render={<span className="flex items-center gap-1" />}>
                <Spinner />
                Counting recordings in the last 7 days
            </Text>
        )
    }
    if (matchCountError) {
        return (
            <Text size="xs" variant="muted" render={<span />}>
                Could not count recordings. You can still apply the filters.
            </Text>
        )
    }
    if (!matchCount || !hasTemplateFilters) {
        return null
    }
    const count = `${matchCount.count}${matchCount.hasMore ? '+' : ''}`
    return (
        <Text size="xs" variant="muted" render={<span />}>
            {matchCount.count === 0
                ? 'No recordings in the last 7 days. Change the filters.'
                : `${count} ${matchCount.count === 1 && !matchCount.hasMore ? 'recording' : 'recordings'} in the last 7 days`}
        </Text>
    )
}

export function QuillFilterTemplateCard({
    template,
    category,
    source,
    onApply,
}: {
    template: ReplayTemplateType
    category: ReplayTemplateCategory
    source: ReplayTemplateUsedSource
    onApply: (filters: Partial<RecordingUniversalFilters>) => void
}): JSX.Element {
    const logicProps = { template, category }
    const { editableVariables, filtersToApply, previewFilters, canApplyFilters, variablesVisible } = useValues(
        sessionReplayTemplatesLogic(logicProps)
    )
    const { showVariables, hideVariables, reportTemplateUsed } = useActions(sessionReplayTemplatesLogic(logicProps))

    return (
        <Card
            size="sm"
            className={variablesVisible ? 'relative ring-2 ring-ring' : 'relative'}
            data-attr="session-replay-template"
            data-ph-capture-attribute-category={category}
            data-ph-capture-attribute-template={template.key}
        >
            <CardHeader>
                <CardTitle className="flex items-center gap-2">
                    {template.icon ? (
                        <span className="flex size-6 items-center justify-center">{template.icon}</span>
                    ) : null}
                    {variablesVisible ? (
                        <span className="flex-1">{template.name}</span>
                    ) : (
                        <Button
                            variant="link-foreground"
                            size="inline"
                            className="flex-1 justify-start text-start after:absolute after:inset-0"
                            onClick={() => showVariables()}
                            data-attr="templates-show-variables"
                        >
                            {template.name}
                        </Button>
                    )}
                    {variablesVisible && (
                        <Button size="icon-sm" aria-label="Close template" onClick={hideVariables}>
                            <IconX />
                        </Button>
                    )}
                </CardTitle>
                <CardDescription>{template.description}</CardDescription>
            </CardHeader>
            {variablesVisible && (
                <CardContent className="flex flex-col gap-3">
                    {/* Variables are edited with the taxonomic filter, which is LemonUI, so they opt out of
                        quill's token scope. */}
                    <div data-not-quill className="flex flex-col gap-3">
                        {editableVariables.map((variable) => (
                            <SingleTemplateVariable key={variable.key} variable={variable} {...logicProps} />
                        ))}
                    </div>
                    <div className="flex flex-col gap-1">
                        <Text size="xs" className="font-semibold" render={<span />}>
                            Filters this will apply
                        </Text>
                        <div className="flex flex-wrap items-center gap-1">
                            {previewFilters.map((filter, index) => (
                                <QuillUniversalFilterChip key={index} filter={filter} />
                            ))}
                            {template.order ? <Badge>Sorted by {template.order.replaceAll('_', ' ')}</Badge> : null}
                            {previewFilters.length === 0 && !template.order ? (
                                <Text size="xs" variant="muted" render={<span />}>
                                    Set a value above to see the filters
                                </Text>
                            ) : null}
                        </div>
                    </div>
                    <MatchCount template={template} category={category} />
                    <div>
                        <Button
                            variant="primary"
                            onClick={() => {
                                reportTemplateUsed(source)
                                onApply(filtersToApply)
                            }}
                            disabledReason={!canApplyFilters ? 'Set a value for at least one variable' : undefined}
                            data-attr="session-replay-filter-template-apply"
                        >
                            Apply filters
                        </Button>
                    </div>
                </CardContent>
            )}
        </Card>
    )
}
