import './hogChat.scss'

import { useState } from 'react'

import { IconArrowUpRight, IconCheck, IconChevronDown, IconChevronRight, IconListCheck } from '@posthog/icons'

import { Link } from 'lib/lemon-ui/Link'
import { stripMarkdown } from 'lib/utils/markdown'

import { hogUrl } from './hogSections'
import type { HogSnapshot } from './replica'

export type ChatTask = NonNullable<HogSnapshot['state']['tasks']>[number]

function taskStatus(task: ChatTask): string {
    if (
        task.column === 'NeedsYou' &&
        !task.action &&
        !task.input_question &&
        !task.review_before_start &&
        task.assignment !== 'Human' &&
        task.result
    ) {
        return 'Failed'
    }
    return { Todo: 'Queued', InProgress: 'Working', NeedsYou: 'Needs you', Done: 'Done' }[task.column] ?? task.column
}

function detail(task: ChatTask, status: string): string {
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
    return status === 'Queued' ? (task.queued ? 'Waiting to start' : 'Not started') : task.worker || status
}

function elapsed(task: ChatTask): string {
    if (!task.created_at || task.column === 'Todo') {
        return ''
    }
    const end = task.column === 'InProgress' ? Date.now() : Date.parse(task.updated_at || task.created_at)
    const seconds = Math.max(0, Math.floor((end - Date.parse(task.created_at)) / 1000))
    if (seconds >= 86400) {
        return `${Math.floor(seconds / 86400)}d ${Math.floor(seconds / 3600) % 24}h`
    }
    if (seconds >= 3600) {
        return `${Math.floor(seconds / 3600)}h ${Math.floor(seconds / 60) % 60}m`
    }
    return `${Math.floor(seconds / 60)}:${String(seconds % 60).padStart(2, '0')}`
}

export function HogChatTasks({ hog, tasks }: { hog: string; tasks: ChatTask[] }): JSX.Element {
    const [folded, setFolded] = useState(false)
    const statuses = tasks.map(taskStatus)
    const summary = ['Failed', 'Needs you', 'Working', 'Queued', 'Done']
        .flatMap((status) => {
            const count = statuses.filter((s) => s === status).length
            return count ? [`${count} ${count > 1 && status === 'Needs you' ? 'need you' : status.toLowerCase()}`] : []
        })
        .join(' · ')
    return (
        <div className="MeepChatTasks" aria-label="Related tasks">
            {tasks.length > 1 && (
                <button
                    className="MeepChatTasks__summary"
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
                    <Link className="MeepChatTasks__row" key={task.id} to={hogUrl(hog, 'tasks', task.id)}>
                        <span
                            className="MeepChatTasks__mark"
                            data-state={statuses[index]}
                            title={statuses[index]}
                            aria-label={statuses[index]}
                        >
                            {statuses[index] === 'Done' && <IconCheck />}
                        </span>
                        <strong>{stripMarkdown(task.title || 'Untitled task')}</strong>
                        <span className="MeepChatTasks__detail">{stripMarkdown(detail(task, statuses[index]))}</span>
                        <small>{elapsed(task)}</small>
                        <IconArrowUpRight />
                    </Link>
                ))}
        </div>
    )
}
