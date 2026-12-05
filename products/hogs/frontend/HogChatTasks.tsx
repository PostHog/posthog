import './hogChat.scss'

import { useState } from 'react'

import { IconArrowUpRight, IconChevronDown, IconChevronRight, IconListCheck } from '@posthog/icons'

import { Link } from 'lib/lemon-ui/Link'
import { stripMarkdown } from 'lib/utils/markdown'

import type { HogTaskApi, HogTopicStateApi } from './generated/api.schemas'
import { hogUrl } from './hogSections'
import { type HogTaskState, HogTaskMark } from './HogTaskMark'
import { heldOutcome, stoppedToTodo } from './hogWorkState'

type TaskHistory = Pick<HogTopicStateApi, 'activity' | 'history'>

const heldStatus = { failed: 'Failed', stopped: 'Stopped', waiting: undefined }

function taskStatus(task: HogTaskApi, live: ReadonlySet<string>, state: TaskHistory | undefined): string {
    const ranByAgent = task.column === 'NeedsYou' && !task.review_before_start && task.assignment !== 'Human'
    const held = ranByAgent && state ? heldStatus[heldOutcome(state, task)] : undefined
    if (held) {
        return held
    }
    if (state && stoppedToTodo(state, task)) {
        return 'Stopped'
    }
    if (task.column === 'InProgress') {
        return live.has(task.id) ? 'Working' : 'In progress'
    }
    return { Todo: 'Queued', NeedsYou: 'Needs you', Done: 'Done' }[task.column] ?? task.column
}

function detail(task: HogTaskApi, status: string): string {
    if (status === 'Stopped') {
        return 'You stopped this task'
    }
    if (status === 'Failed' || status === 'Done') {
        return task.result?.split('\n').find((line) => line.trim()) || status
    }
    if (status === 'Needs you') {
        return (
            task.input_question ||
            (task.review_before_start
                ? 'Starts once you approve'
                : task.action
                  ? `Approve “${task.action.label}”`
                  : 'Waiting for your approval')
        )
    }
    if (status === 'Queued') {
        return task.queued ? 'Waiting to start' : 'Not started'
    }
    return status === 'Working' ? task.worker || status : status
}

function elapsed(task: HogTaskApi, status: string): string {
    if (!task.created_at || task.column === 'Todo') {
        return ''
    }
    const end = status === 'Working' ? Date.now() : Date.parse(task.updated_at || task.created_at)
    const seconds = Math.max(0, Math.floor((end - Date.parse(task.created_at)) / 1000))
    if (seconds >= 86400) {
        return `${Math.floor(seconds / 86400)}d ${Math.floor(seconds / 3600) % 24}h`
    }
    if (seconds >= 3600) {
        return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`
    }
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

const markState: Record<string, HogTaskState> = {
    Queued: 'Todo',
    Working: 'InProgress',
    'In progress': 'InProgress',
    'Needs you': 'NeedsYou',
    Done: 'Done',
    Failed: 'Failed',
    Stopped: 'Stopped',
}

export function HogChatTasks({
    hog,
    tasks,
    live,
    state,
}: {
    hog: string
    tasks: HogTaskApi[]
    live: ReadonlySet<string>
    state: TaskHistory | undefined
}): JSX.Element {
    const [folded, setFolded] = useState(false)
    const statuses = tasks.map((task) => taskStatus(task, live, state))
    const summary = ['Failed', 'Needs you', 'Working', 'In progress', 'Queued', 'Stopped', 'Done']
        .flatMap((status) => {
            const count = statuses.filter((s) => s === status).length
            return count ? [`${count} ${count > 1 && status === 'Needs you' ? 'need you' : status.toLowerCase()}`] : []
        })
        .join(' · ')
    return (
        <div className="HogsChatTasks" aria-label="Related tasks">
            {tasks.length > 1 && (
                <button
                    className="HogsChatTasks__summary"
                    type="button"
                    aria-expanded={!folded}
                    onClick={() => setFolded(!folded)}
                >
                    <IconListCheck />
                    <strong>{tasks.length} tasks</strong>
                    <span>{summary}</span>
                    {folded ? <IconChevronRight /> : <IconChevronDown />}
                </button>
            )}
            {(!folded || tasks.length === 1) &&
                tasks.map((task, index) => (
                    <Link className="HogsChatTasks__row" key={task.id} to={hogUrl(hog, 'tasks', task.id)}>
                        <HogTaskMark state={markState[statuses[index]] ?? 'Todo'} />
                        <strong>{stripMarkdown(task.title || 'Untitled task')}</strong>
                        <span className="HogsChatTasks__detail">{stripMarkdown(detail(task, statuses[index]))}</span>
                        <small>{elapsed(task, statuses[index])}</small>
                        <IconArrowUpRight />
                    </Link>
                ))}
        </div>
    )
}
