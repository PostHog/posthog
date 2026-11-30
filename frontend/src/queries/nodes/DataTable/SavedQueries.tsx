import { deepEqual as equal } from 'fast-equals'
import { useValues } from 'kea'

import { IconChevronDown } from '@posthog/icons'
import {
    Button,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuTrigger,
} from '@posthog/quill'

import { LemonButton, LemonButtonWithDropdown } from 'lib/lemon-ui/LemonButton'
import { useQuillSurface } from 'lib/ui/QuillSurface/quillSurfaceContext'
import { teamLogic } from 'scenes/teamLogic'

import { getEventsQueriesForTeam } from '~/queries/nodes/DataTable/defaultEventsQuery'
import { DataTableNode, EventsQuery } from '~/queries/schema/schema-general'

interface SavedQueriesProps {
    query: DataTableNode
    setQuery?: (query: DataTableNode) => void
}

export function SavedQueries({ query, setQuery }: SavedQueriesProps): JSX.Element | null {
    const { currentTeam } = useValues(teamLogic)
    const quillSurface = useQuillSurface()

    if (!setQuery || !currentTeam) {
        return null
    }

    const eventsQueries = getEventsQueriesForTeam(currentTeam)
    const { filterTestAccounts, ...sourceForComparison } = query.source as EventsQuery
    let selectedTitle = Object.keys(eventsQueries).find((key) => equal(eventsQueries[key], sourceForComparison))

    if (!selectedTitle) {
        // is there any query that only changed the dates
        selectedTitle = Object.keys(eventsQueries).find((key) => {
            return equal(
                { ...eventsQueries[key], before: '', after: '' },
                { ...sourceForComparison, before: '', after: '' }
            )
        })
    }
    if (!selectedTitle) {
        selectedTitle = 'Custom query'
    }

    const applyQuery = (eventsQuery: EventsQuery): void =>
        setQuery({
            ...query,
            source: filterTestAccounts !== undefined ? { ...eventsQuery, filterTestAccounts } : eventsQuery,
        })

    if (quillSurface) {
        return (
            <DropdownMenu>
                <DropdownMenuTrigger
                    render={
                        <Button variant="outline">
                            {selectedTitle}
                            <IconChevronDown />
                        </Button>
                    }
                />
                <DropdownMenuContent align="start">
                    <DropdownMenuRadioGroup
                        value={selectedTitle}
                        onValueChange={(title) => {
                            const eventsQuery = eventsQueries[title as string]
                            if (eventsQuery) {
                                applyQuery(eventsQuery)
                            }
                        }}
                    >
                        {Object.keys(eventsQueries).map((title) => (
                            <DropdownMenuRadioItem key={title} value={title}>
                                {title}
                            </DropdownMenuRadioItem>
                        ))}
                    </DropdownMenuRadioGroup>
                </DropdownMenuContent>
            </DropdownMenu>
        )
    }

    return (
        <LemonButtonWithDropdown
            dropdown={{
                matchWidth: false,
                overlay: Object.entries(eventsQueries).map(([title, eventsQuery]) => (
                    <LemonButton
                        key={title}
                        fullWidth
                        active={title === selectedTitle}
                        onClick={() => applyQuery(eventsQuery)}
                    >
                        {title}
                    </LemonButton>
                )),
            }}
            size="small"
            type="secondary"
        >
            {selectedTitle}
        </LemonButtonWithDropdown>
    )
}
