import { LemonSkeleton } from '@posthog/lemon-ui'

import type { SessionListItemApi, SessionPreviewApi } from '../../../generated/api.schemas'
import { ListErrorState } from '../../lists/components/ListErrorState'
import type { CellLoads, TraceCellLoad } from '../../shared/cellLoads'
import { RecentSessionRow } from './RecentSessionRow'

const UNREAD: TraceCellLoad<never> = { status: 'loading' }

export interface RecentSessionsListProps {
    /** Ready with sessions only: the drawer leaves the section out once the read finds none. */
    sessions: TraceCellLoad<SessionListItemApi[]>
    titles: CellLoads<SessionPreviewApi>
    sessionHref: (session: SessionListItemApi) => string
    onRetry: () => void
    /** The drawer's data-attr, which the list's controls suffix. */
    'data-attr': string
}

export function RecentSessionsList({
    sessions,
    titles,
    sessionHref,
    onRetry,
    'data-attr': dataAttr,
}: RecentSessionsListProps): JSX.Element {
    if (sessions.status === 'loading') {
        return <LemonSkeleton repeat={3} className="h-10" />
    }
    if (sessions.status === 'error') {
        return (
            <ListErrorState
                title="Couldn't load recent sessions"
                description="Try again. If it keeps happening, contact support."
                retry={{ onClick: onRetry, 'data-attr': `${dataAttr}-recent-sessions-retry` }}
            />
        )
    }
    return (
        <ul className="m-0 flex list-none flex-col gap-1 p-0">
            {sessions.value.map((session) => (
                <RecentSessionRow
                    key={session.id}
                    session={session}
                    title={titles.get(session.id) ?? UNREAD}
                    href={sessionHref(session)}
                />
            ))}
        </ul>
    )
}
