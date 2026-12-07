import posthog from 'posthog-js'

import { LemonInputSelect } from 'lib/lemon-ui/LemonInputSelect'
import { NotebooksListFilters } from 'scenes/notebooks/NotebooksTable/notebooksTableLogic'

import { NotebookNodeType } from '../types'

export const fromNodeTypeToLabel: Omit<
    Record<NotebookNodeType, string>,
    | NotebookNodeType.Backlink
    | NotebookNodeType.PersonFeed
    | NotebookNodeType.PersonProperties
    | NotebookNodeType.GroupProperties
    | NotebookNodeType.Map
    | NotebookNodeType.Mention
    | NotebookNodeType.Embed
    | NotebookNodeType.Latex
    | NotebookNodeType.MarkdownNotebook
    | NotebookNodeType.GeneratedWidget
> = {
    [NotebookNodeType.FeatureFlag]: 'Feature flags',
    [NotebookNodeType.FeatureFlagCodeExample]: 'Feature flag Code Examples',
    [NotebookNodeType.Experiment]: 'Experiments',
    [NotebookNodeType.EarlyAccessFeature]: 'Early Access Features',
    [NotebookNodeType.Survey]: 'Surveys',
    [NotebookNodeType.Image]: 'Images',
    [NotebookNodeType.Person]: 'Persons',
    [NotebookNodeType.Query]: 'Queries',
    [NotebookNodeType.Dashboard]: 'Dashboards',
    [NotebookNodeType.Action]: 'Actions',
    [NotebookNodeType.Workflow]: 'Workflows',
    [NotebookNodeType.PythonV2]: 'Python',
    [NotebookNodeType.SQLV2]: 'SQL',
    [NotebookNodeType.Recording]: 'Session recordings',
    [NotebookNodeType.RecordingPlaylist]: 'Session replay playlists',
    [NotebookNodeType.ReplayTimestamp]: 'Session recording comments',
    [NotebookNodeType.Cohort]: 'Cohorts',
    [NotebookNodeType.Group]: 'Groups',
    [NotebookNodeType.TaskCreate]: 'Task suggestions',
    [NotebookNodeType.LLMTrace]: 'LLM traces',
    [NotebookNodeType.Issues]: 'Issues',
    [NotebookNodeType.ErrorTrackingIssue]: 'Error tracking issues',
    [NotebookNodeType.UsageMetrics]: 'Usage metrics',
    [NotebookNodeType.ZendeskTickets]: 'Zendesk tickets',
    [NotebookNodeType.RelatedGroups]: 'Related groups',
    [NotebookNodeType.CustomerJourney]: 'Customer journey',
    [NotebookNodeType.SupportTickets]: 'Support tickets',
}

export const containsTypeOptions: { value: NotebookNodeType; label: string }[] = Object.entries(fromNodeTypeToLabel)
    .filter((entry) => entry[1] !== '')
    .map(([type, label]) => ({ value: type as NotebookNodeType, label }))

export function applyContainsFilter(
    setFilters: (selection: Partial<NotebooksListFilters>) => void,
    contains: string[]
): void {
    posthog.capture('notebook containing filter applied')
    setFilters({ contains: contains.map((x) => x as NotebookNodeType) })
}

export function ContainsTypeFilters({
    filters,
    setFilters,
}: {
    filters: NotebooksListFilters
    setFilters: (selection: Partial<NotebooksListFilters>) => void
}): JSX.Element {
    return (
        <div className="flex items-center gap-2">
            <span>Containing:</span>
            <LemonInputSelect
                mode="multiple"
                placeholder="Any content"
                options={containsTypeOptions.map(({ value, label }) => ({ key: value, label }))}
                value={filters.contains}
                onChange={(newValue: string[]) => applyContainsFilter(setFilters, newValue)}
                data-attr="notebooks-list-contains-filters"
            />
        </div>
    )
}
