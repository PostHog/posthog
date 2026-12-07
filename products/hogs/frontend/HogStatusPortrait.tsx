import './hogStatus.scss'

import { QuillHoverCard } from 'lib/components/QuillHoverCard/QuillHoverCard'

import type { HogSnapshotApi } from './generated/api.schemas'
import { HogChatActivity } from './HogChatActivity'
import { HogDotsSpinner } from './HogDotsSpinner'
import { HogPortrait } from './HogPortrait'
import { HOG_STATUS_LABELS, hogStatus } from './hogStatus'
import { needTitle } from './hogWorkState'
import { hogWorking } from './replica'

export function HogStatusPortrait({
    project,
    snapshot,
    size,
}: {
    project: number
    snapshot: HogSnapshotApi
    size: number
}): JSX.Element {
    const { status, need } = hogStatus(snapshot)
    const badge = status === 'waiting' && hogWorking(snapshot) ? 'working' : status
    const topic = snapshot.state.topic
    const thread = snapshot.live?.threads.at(-1)
    const tasks = snapshot.state.tasks.filter(
        (task) => snapshot.live?.tasks.includes(task.id) && task.assignment !== 'ChatAnswer'
    )
    return (
        <QuillHoverCard
            side="bottom"
            align="start"
            className="HogsStatusCard"
            content={
                <div className="HogsStatusCard__body" data-attr="hogs-status-card">
                    <p className="HogsStatusCard__state" data-status={status}>
                        {status === 'working' ? (
                            <HogDotsSpinner size={12} className="HogsStatusCard__spinner" />
                        ) : (
                            <span className="HogsStatusCard__dot" aria-hidden />
                        )}
                        {HOG_STATUS_LABELS[status]}
                    </p>
                    {need && <p className="HogsStatusCard__line">{needTitle(snapshot.state, need)}</p>}
                    {thread && (
                        <HogChatActivity
                            project={project}
                            hog={topic.id}
                            thread={thread}
                            revision={snapshot.revision}
                        />
                    )}
                    {tasks.map((task) => (
                        <p key={task.id} className="HogsStatusCard__line">
                            Working on “{task.title}”
                        </p>
                    ))}
                    {!!snapshot.live?.scouts?.length && <p className="HogsStatusCard__line">Running goal research</p>}
                    {status === 'idle' && <p className="HogsStatusCard__line">Nothing is running.</p>}
                </div>
            }
        >
            <span
                className="HogsStatus"
                data-status={badge}
                role="img"
                aria-label={`${topic.name}: ${HOG_STATUS_LABELS[status]}`}
            >
                <HogPortrait topic={topic} size={size} />
                {badge !== 'idle' && (
                    <span className="HogsStatus__badge" aria-hidden>
                        {badge === 'working' ? <HogDotsSpinner size={11} /> : badge === 'blocked' ? '!' : null}
                    </span>
                )}
            </span>
        </QuillHoverCard>
    )
}
