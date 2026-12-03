import { useActions, useValues } from 'kea'

import { IconRefresh } from '@posthog/icons'
import { LemonButton, LemonInput, LemonInputSelect, LemonSegmentedButton, LemonSelect } from '@posthog/lemon-ui'

import {
    AI_HANDOFF_REASONS,
    aiHandoffReasonDescription,
    aiHandoffReasonLabel,
} from '../../scenes/aiHandoffs/aiHandoffReasons'
import {
    type AiHandoffAssigneeFilter,
    type AiHandoffReasonFilter,
    aiHandoffsSceneLogic,
} from '../../scenes/aiHandoffs/aiHandoffsSceneLogic'
import { type TicketPriority, channelOptions, priorityMultiselectOptions } from '../../types'

const ASSIGNEE_OPTIONS: { value: AiHandoffAssigneeFilter; label: string }[] = [
    { value: 'all', label: 'Any assignee' },
    { value: 'me', label: 'Assigned to me' },
    { value: 'unassigned', label: 'Unassigned' },
]

export function AiHandoffsFilters(): JSX.Element {
    const { counts, reasonFilter, assigneeFilter, channelFilter, priorityFilter, searchQuery, pageLoading } =
        useValues(aiHandoffsSceneLogic)
    const { setReasonFilter, setAssigneeFilter, setChannelFilter, setPriorityFilter, setSearchQuery, loadPage } =
        useActions(aiHandoffsSceneLogic)

    const withCount = (label: string, count: number | undefined): JSX.Element => (
        <span className="flex items-center gap-1.5">
            <span>{label}</span>
            {count !== undefined && <span className="text-secondary tabular-nums">{count}</span>}
        </span>
    )

    return (
        <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-2">
                <LemonSegmentedButton<AiHandoffReasonFilter>
                    size="small"
                    value={reasonFilter}
                    onChange={setReasonFilter}
                    options={[
                        { value: 'all', label: withCount('All', counts?.total), 'data-attr': 'ai-handoffs-reason-all' },
                        ...AI_HANDOFF_REASONS.map((reason) => ({
                            value: reason,
                            label: withCount(aiHandoffReasonLabel[reason], counts?.[reason]),
                            tooltip: aiHandoffReasonDescription[reason],
                            'data-attr': `ai-handoffs-reason-${reason}`,
                        })),
                    ]}
                />
                <LemonInput
                    type="search"
                    placeholder="Search by ticket #, name, email, or message..."
                    value={searchQuery}
                    onChange={setSearchQuery}
                    size="small"
                    className="min-w-64"
                    // Matches MAX_SEARCH_LENGTH in ticket_filters.py. The backend ignores longer searches.
                    maxLength={200}
                />
                <LemonSelect<AiHandoffAssigneeFilter>
                    size="small"
                    value={assigneeFilter}
                    onChange={setAssigneeFilter}
                    options={ASSIGNEE_OPTIONS}
                    data-attr="ai-handoffs-assignee-filter"
                />
                <LemonSelect
                    size="small"
                    value={channelFilter}
                    onChange={setChannelFilter}
                    options={channelOptions}
                    data-attr="ai-handoffs-channel-filter"
                />
                <div className="w-44">
                    <LemonInputSelect
                        mode="multiple"
                        size="small"
                        placeholder="Any priority"
                        value={priorityFilter}
                        onChange={(values) => setPriorityFilter(values as TicketPriority[])}
                        options={priorityMultiselectOptions}
                        data-attr="ai-handoffs-priority-filter"
                    />
                </div>
            </div>
            <LemonButton
                type="tertiary"
                icon={<IconRefresh />}
                loading={pageLoading}
                disabledReason={pageLoading ? 'Loading handoffs...' : undefined}
                onClick={() => loadPage()}
                size="small"
                data-attr="ai-handoffs-refresh"
                tooltip="Refresh"
            />
        </div>
    )
}
