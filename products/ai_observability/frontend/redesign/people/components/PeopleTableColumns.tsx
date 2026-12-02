import { LemonTag } from '@posthog/lemon-ui'

import { LemonTableColumns } from 'lib/lemon-ui/LemonTable'
import { humanFriendlyNumber } from 'lib/utils/numbers'

import { AiObservabilityPeopleListOrder, type PersonListItemApi } from '../../../generated/api.schemas'
import { sortableColumn } from '../../lists/components/sortableColumn'
import type { CellLoads } from '../../shared/cellLoads'
import { FirstSeenCell } from '../../shared/components/FirstSeenCell'
import { FirstSeen, isNew } from '../../shared/firstSeen'
import { formatCostUsd } from '../../shared/formatCost'
import { ShortTimestamp } from '../../trace/components/ShortTimestamp'
import { TraceCellValue } from '../../traces/components/TraceCellValue'
import { TracePersonCell } from '../../traces/components/TracePersonCell'

export interface PeopleTableColumnsOptions {
    /** The order the list is sorted by, or null before the list knows it. */
    order: AiObservabilityPeopleListOrder | null
    onOrder: (order: AiObservabilityPeopleListOrder) => void
    firstSeen: CellLoads<FirstSeen>
    /** The project's timezone, which first seen dates are shown in. */
    timezone: string
    'data-attr': string
}

function CountValue({ count }: { count: number }): JSX.Element {
    return <TraceCellValue>{count > 0 ? humanFriendlyNumber(count) : null}</TraceCellValue>
}

export function peopleTableColumns({
    order,
    onOrder,
    firstSeen,
    timezone,
    'data-attr': dataAttr,
}: PeopleTableColumnsOptions): LemonTableColumns<PersonListItemApi> {
    const sortable = sortableColumn<PersonListItemApi, AiObservabilityPeopleListOrder>({
        order,
        onOrder,
        'data-attr': dataAttr,
    })

    return [
        {
            title: 'Person',
            key: 'person',
            render: (_, item) => <TracePersonCell person={item.person} status="ready" maxWidthClassName="max-w-full" />,
        },
        {
            title: 'Sessions',
            key: 'sessions',
            align: 'right',
            tooltip: "Sessions this person's events belong to. A session with several people counts for each of them.",
            render: (_, { sessionCount }) => <CountValue count={sessionCount} />,
        },
        {
            title: 'Traces',
            key: 'traces',
            align: 'right',
            tooltip: 'Traces with an event from this person. A trace with several people counts for each of them.',
            render: (_, { traceCount }) => <CountValue count={traceCount} />,
        },
        {
            ...sortable('Cost', AiObservabilityPeopleListOrder.Cost),
            align: 'right',
            tooltip:
                "The cost of this person's own events. In a trace with several people, each counts only their own events.",
            render: (_, { cost }) => <TraceCellValue>{cost !== null ? formatCostUsd(cost) : null}</TraceCellValue>,
        },
        {
            title: 'First seen',
            key: 'first_seen',
            render: (_, { id }) => (
                <div className="flex flex-wrap items-center gap-1">
                    <FirstSeenCell load={firstSeen.get(id)} timezone={timezone} />
                    {isNew(firstSeen.get(id)) ? (
                        <LemonTag type="highlight" size="small">
                            New
                        </LemonTag>
                    ) : null}
                </div>
            ),
        },
        {
            ...sortable('Last seen', AiObservabilityPeopleListOrder.LastSeen),
            render: (_, { lastSeen }) => <ShortTimestamp time={lastSeen} />,
        },
    ]
}
