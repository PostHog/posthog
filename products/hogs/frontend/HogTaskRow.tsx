import './hogWork.scss'

import { LinkPrimitive } from 'lib/lemon-ui/Link'

import type { HogTaskApi } from './generated/api.schemas'
import { hogUrl } from './hogSections'
import { HogTaskMark } from './HogTaskMark'
import { columns } from './hogWorkState'

export function HogTaskRow({ hog, task, working }: { hog: string; task: HogTaskApi; working: boolean }): JSX.Element {
    const status = working ? 'Working' : task.queued && task.column === 'Todo' ? 'Queued' : columns[task.column]
    return (
        <LinkPrimitive
            className="HogsWorkRow no-underline"
            to={hogUrl(hog, 'tasks', task.id)}
            data-attr="hogs-task-open"
        >
            <span className="flex" aria-hidden="true">
                <HogTaskMark state={working ? 'InProgress' : task.column} />
            </span>
            <strong className="flex-1">{task.title}</strong>
            <small className="shrink-0">{status}</small>
        </LinkPrimitive>
    )
}
