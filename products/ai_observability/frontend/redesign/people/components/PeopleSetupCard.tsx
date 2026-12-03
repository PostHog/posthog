import { dayjs } from 'lib/dayjs'
import { LemonTable } from 'lib/lemon-ui/LemonTable'

import type { PersonListItemApi } from '../../../generated/api.schemas'
import type { CellLoads } from '../../shared/cellLoads'
import { SetupState } from '../../shared/components/SetupState'
import type { FirstSeen } from '../../shared/firstSeen'
import { peopleTableColumns } from './PeopleTableColumns'

export interface PeopleSetupCardProps {
    docsUrl: string
    tracesHref: string
}

function examplePerson(email: string, traceCount: number, cost: number, hoursAgo: number): PersonListItemApi {
    return {
        id: email,
        person: { distinctId: email, label: email },
        anonymous: false,
        sessionCount: Math.ceil(traceCount / 4),
        traceCount,
        cost,
        firstSeenInRange: dayjs().subtract(6, 'day').toISOString(),
        lastSeen: dayjs().subtract(hoursAgo, 'hour').toISOString(),
    }
}

function examplePeople(): PersonListItemApi[] {
    return [
        examplePerson('ada@example.com', 48, 12.4, 1),
        examplePerson('grace@example.com', 36, 9.85, 2),
        examplePerson('alan@example.com', 22, 6.1, 4),
        examplePerson('katherine@example.com', 17, 4.75, 6),
        examplePerson('linus@example.com', 9, 3.2, 9),
    ]
}

function exampleFirstSeen(people: PersonListItemApi[]): CellLoads<FirstSeen> {
    return new Map(
        people.map((person) => [
            person.id,
            {
                status: 'ready',
                value: { firstSeen: dayjs().subtract(20, 'day').toISOString(), checkedFrom: '', isNew: false },
            },
        ])
    )
}

export function PeopleSetupCard({ docsUrl, tracesHref }: PeopleSetupCardProps): JSX.Element {
    const people = examplePeople()
    const columns = peopleTableColumns({
        order: null,
        onOrder: () => {},
        firstSeen: exampleFirstSeen(people),
        timezone: 'UTC',
        'data-attr': 'ai-observability-people-setup-example',
    })
    return (
        <SetupState
            title="See who uses your AI"
            description={
                <>
                    Every person in this date range is anonymous. Send <code>posthog_distinct_id</code> with your LLM
                    calls to link each trace to the person who made it, or turn on Include anonymous to list them as
                    they are.
                </>
            }
            primaryAction={{
                label: 'Read the docs',
                to: docsUrl,
                targetBlank: true,
                // pinned: autocapture dashboards and tests select the setup card's actions by these values
                'data-attr': 'ai-observability-people-setup-docs',
            }}
            secondaryAction={{
                label: 'View traces instead',
                to: tracesHref,
                'data-attr': 'ai-observability-people-setup-traces',
            }}
            example={<LemonTable columns={columns} dataSource={people} rowKey="id" size="small" />}
        />
    )
}
