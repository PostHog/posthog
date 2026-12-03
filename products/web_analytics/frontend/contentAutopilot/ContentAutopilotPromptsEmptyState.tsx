import { useActions, useValues } from 'kea'

import { Button, Empty, EmptyContent, EmptyDescription, EmptyHeader, EmptyTitle } from '@posthog/quill'

import { contentAutopilotLogic } from './contentAutopilotLogic'
import { contentAutopilotPromptsLogic } from './contentAutopilotPromptsLogic'

type PromptsEmptyKind = 'needs-improvement' | 'no-competitors' | 'no-competitors-only' | 'no-match'

const TITLES: Record<PromptsEmptyKind, string> = {
    'needs-improvement': 'No prompts need improvement',
    'no-competitors': 'Add competitors to see this',
    'no-competitors-only': 'No prompt names only a competitor in this range',
    'no-match': 'No prompts match these filters',
}

const DESCRIPTIONS: Partial<Record<PromptsEmptyKind, string>> = {
    'needs-improvement':
        'A prompt shows here when an AI assistant answered it in the selected date range without citing your site.',
    'no-competitors':
        'This list shows the prompts whose answers name a competitor and never you. Confirm the competitors to track in settings.',
}

/** The prompt list with no rows. An empty "only competitors named" list tells "none in this range" apart from
 *  "no competitor to compare with". */
export const ContentAutopilotPromptsEmptyState = ({
    narrowed,
    onClearFilters,
}: {
    narrowed: boolean
    onClearFilters: () => void
}): JSX.Element => {
    const { needsImprovement, coverage, tracksCompetitors } = useValues(contentAutopilotPromptsLogic)
    const { setWorkspaceTab } = useActions(contentAutopilotLogic)

    const kind: PromptsEmptyKind = needsImprovement
        ? 'needs-improvement'
        : coverage !== 'competitors_only'
          ? 'no-match'
          : tracksCompetitors === false
            ? 'no-competitors'
            : 'no-competitors-only'
    const description = DESCRIPTIONS[kind]

    return (
        <Empty>
            <EmptyHeader>
                <EmptyTitle>{TITLES[kind]}</EmptyTitle>
                {description ? <EmptyDescription>{description}</EmptyDescription> : null}
            </EmptyHeader>
            {kind === 'no-competitors' ? (
                <EmptyContent>
                    <Button
                        variant="outline"
                        onClick={() => setWorkspaceTab('settings')}
                        data-attr="content-autopilot-prompts-competitors-only-add-competitors"
                    >
                        Open settings
                    </Button>
                </EmptyContent>
            ) : narrowed ? (
                <EmptyContent>
                    <Button
                        variant="outline"
                        onClick={onClearFilters}
                        data-attr="content-autopilot-prompts-empty-clear-filters"
                    >
                        Clear filters
                    </Button>
                </EmptyContent>
            ) : null}
        </Empty>
    )
}
