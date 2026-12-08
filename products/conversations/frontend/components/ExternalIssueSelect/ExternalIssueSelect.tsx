import { useActions, useValues } from 'kea'

import { LemonInputSelect } from '@posthog/lemon-ui'

import { GitHubRepositoryPicker } from 'lib/integrations/GitHubIntegrationHelpers'

import type { ExternalIssueSearchResultApi } from '../../generated/api.schemas'
import type { IssueTrackerKind } from '../TicketLinkedIssuesPanel/issueTrackers'
import { externalIssueSearchLogic } from './externalIssueSearchLogic'

export interface ExternalIssueSelectProps {
    integrationId: number
    kind: IssueTrackerKind
    value?: ExternalIssueSearchResultApi | null
    onChange?: (value: ExternalIssueSearchResultApi | null) => void
}

function displayId(result: ExternalIssueSearchResultApi, kind: IssueTrackerKind): string {
    const id = (kind === 'github' || kind === 'gitlab') && !result.id.startsWith('#') ? `#${result.id}` : result.id
    // A GitHub search mixes issues and pull requests, and their numbers look the same.
    return result.external_context.resource_type === 'pull_request' ? `Pull request ${id}` : id
}

function resultKey(result: ExternalIssueSearchResultApi): string {
    return result.url || result.id
}

/**
 * Searches one integration for an issue to link. A GitHub search also finds pull requests.
 * Works as a LemonField child: value and onChange carry the picked result.
 */
export function ExternalIssueSelect({ integrationId, kind, value, onChange }: ExternalIssueSelectProps): JSX.Element {
    const requiresRepository = kind === 'github'
    const logic = externalIssueSearchLogic({ integrationId, requiresRepository })
    const { repository, results, resultsLoading } = useValues(logic)
    const { setRepository, searchIssues } = useActions(logic)

    // The picked issue stays an option when a new search no longer returns it.
    const shown =
        value && !results.some((result) => resultKey(result) === resultKey(value)) ? [value, ...results] : results

    return (
        <div className="flex flex-col gap-y-2">
            {requiresRepository && (
                <GitHubRepositoryPicker
                    integrationId={integrationId}
                    value={repository}
                    onChange={(newRepository) => {
                        setRepository(newRepository ?? '')
                        onChange?.(null)
                    }}
                />
            )}
            <LemonInputSelect
                mode="single"
                data-attr="ticket-link-issue-select"
                placeholder={requiresRepository && !repository ? 'Choose a repository first' : 'Search by title or ID'}
                disabled={requiresRepository && !repository}
                loading={resultsLoading}
                // The tracker already matched the query; filtering again here would hide matches on the ID.
                disableFiltering
                options={shown.map((result) => ({
                    key: resultKey(result),
                    label: `${result.title} ${displayId(result, kind)}`,
                    labelComponent: (
                        <span className="flex items-center justify-between gap-2 min-w-0 w-full">
                            <span className="truncate">{result.title}</span>
                            <span className="text-muted shrink-0">{displayId(result, kind)}</span>
                        </span>
                    ),
                }))}
                value={value ? [resultKey(value)] : []}
                onInputChange={(query) => {
                    searchIssues(query)
                    if (query.trim() && value) {
                        onChange?.(null)
                    }
                }}
                onChange={(selection) => {
                    const picked = shown.find((result) => resultKey(result) === selection[0])
                    onChange?.(picked ?? null)
                }}
            />
        </div>
    )
}
