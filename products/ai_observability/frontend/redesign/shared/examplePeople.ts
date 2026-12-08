import { dayjs } from 'lib/dayjs'

import type { PersonListItemApi } from '../../generated/api.schemas'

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

/** Invented Hedgebox users that setup states show behind their card, most expensive first. */
export function examplePeople(): PersonListItemApi[] {
    return [
        examplePerson('max@example.com', 48, 12.4, 1),
        examplePerson('spike@example.com', 36, 9.85, 2),
        examplePerson('prickles@example.com', 22, 6.1, 4),
        examplePerson('hazel@example.com', 17, 4.75, 6),
        examplePerson('bramble@example.com', 9, 3.2, 9),
    ]
}
