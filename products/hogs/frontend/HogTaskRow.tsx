import './hogWork.scss'

import { IconSparkles } from '@posthog/icons'

import type { HogTaskApi } from './generated/api.schemas'
import { HogTaskMark } from './HogTaskMark'
import { HogTime } from './HogTime'

export function HogTaskRow({
    task,
    onOpen,
    properties,
    subtasks = 0,
    working,
}: {
    task: HogTaskApi
    onOpen: () => void
    properties: string[]
    subtasks?: number
    working: boolean
}): JSX.Element {
    const showModel = properties.includes('Model') && !!task.model
    const queued = task.queued && task.column === 'Todo'
    return (
        <button
            type="button"
            className="HogsWorkRow"
            draggable
            onDragStart={(event) => event.dataTransfer.setData('application/x-hogs-task', task.id)}
            onClick={onOpen}
        >
            <HogTaskMark state={task.column} />
            <strong className="flex-1">
                {task.parent && (
                    <span className="HogsSubtaskMark" title="Subtask">
                        ↳{' '}
                    </span>
                )}
                {task.title}
            </strong>
            <span className="HogsWorkRow__meta">
                {subtasks > 0 && (
                    <small>
                        {subtasks} {subtasks === 1 ? 'subtask' : 'subtasks'}
                    </small>
                )}
                {working && <small>Working</small>}
                {queued && <small>Queued</small>}
                {showModel && (
                    <span className="HogsModelMark" title={task.model} aria-label={task.model}>
                        <IconSparkles />
                    </span>
                )}
                {properties.includes('Date') && (
                    <small>
                        <HogTime time={task.updated_at} popover={false} />
                    </small>
                )}
            </span>
        </button>
    )
}
