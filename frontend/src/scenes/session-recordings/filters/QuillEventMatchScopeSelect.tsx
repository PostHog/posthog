import { Select, SelectContent, SelectItem, SelectTrigger, SelectValue, Text } from '@posthog/quill'

import { useFeatureFlag } from 'lib/hooks/useFeatureFlag'

import { RecordingUniversalFilters } from '~/types'

type EventMatchScope = NonNullable<RecordingUniversalFilters['event_match_scope']>

const SCOPE_OPTIONS: { value: EventMatchScope; label: string; title: string; description: string }[] = [
    {
        value: 'session',
        label: 'in the whole session',
        title: 'In the whole session',
        description:
            'Events count wherever they happen in the session, including before the recording started or after it ended',
    },
    {
        value: 'recording',
        label: 'only during recording',
        title: 'Only during recording',
        description: 'Events count from one minute before the recording starts until one minute after it ends',
    },
]

export function QuillEventMatchScopeSelect({
    filters,
    setFilters,
}: {
    filters: RecordingUniversalFilters
    setFilters: (filters: Partial<RecordingUniversalFilters>) => void
}): JSX.Element | null {
    const enabled = useFeatureFlag('REPLAY_EVENT_MATCH_SCOPE')
    if (!enabled) {
        return null
    }

    return (
        <Select
            value={filters.event_match_scope ?? 'session'}
            onValueChange={(scope) =>
                setFilters({ event_match_scope: scope === 'recording' ? 'recording' : undefined })
            }
        >
            <SelectTrigger aria-label="Where events count" data-attr="replay-filters-event-match-scope">
                <SelectValue>
                    {(value: EventMatchScope) => SCOPE_OPTIONS.find((option) => option.value === value)?.label}
                </SelectValue>
            </SelectTrigger>
            <SelectContent>
                {SCOPE_OPTIONS.map((option) => (
                    <SelectItem key={option.value} value={option.value}>
                        <span className="flex flex-col max-w-80">
                            <span>{option.title}</span>
                            <Text size="xs" variant="muted" render={<span />}>
                                {option.description}
                            </Text>
                        </span>
                    </SelectItem>
                ))}
            </SelectContent>
        </Select>
    )
}
