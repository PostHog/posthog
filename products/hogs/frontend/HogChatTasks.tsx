import './hogChat.scss'

import { useState } from 'react'

import { IconArrowUpRight, IconChevronDown, IconChevronRight, IconListCheck } from '@posthog/icons'

import { dayjs } from 'lib/dayjs'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { stripMarkdown } from 'lib/utils/markdown'

import type { HogGoalProposalApi, HogTaskApi, HogTopicStateApi } from './generated/api.schemas'
import { hogUrl } from './hogSections'
import { type HogTaskState, HogTaskMark } from './HogTaskMark'
import { heldOutcome, stoppedToTodo } from './hogWorkState'

type TaskHistory = Pick<HogTopicStateApi, 'activity' | 'history' | 'goal_proposals' | 'threads'>

const heldStatus = { failed: 'Failed', stopped: 'Stopped', waiting: undefined }

function proposalOf(task: HogTaskApi, state: TaskHistory | undefined): HogGoalProposalApi | undefined {
    return task.proposal_id ? state?.goal_proposals?.[task.proposal_id] : undefined
}

function proposalStatus(task: HogTaskApi, proposal: HogGoalProposalApi | undefined): string | undefined {
    const outcome = proposal?.build_result?.outcome
    if (proposal?.status === 'ready') {
        return 'Ready for review'
    }
    if (proposal?.status === 'completed') {
        return proposal.live_at ? 'Live' : 'Done'
    }
    if (proposal?.status === 'closed') {
        return 'Closed'
    }
    const unfinished = outcome === 'no_change' || outcome === 'incomplete'
    return proposal?.status === 'approved' && unfinished && task.column === 'NeedsYou' ? 'Not finished' : undefined
}

function retryAsked(proposal: HogGoalProposalApi | undefined, state: TaskHistory | undefined): boolean {
    const need = state?.threads.find((thread) => thread.id === proposal?.result_thread)?.need
    return need?.kind === 'change_retry' && need.status === 'open'
}

function liveDate(at: string): string {
    const day = dayjs(at)
    return day.format(day.year() === dayjs().year() ? 'MMM D' : 'MMM D, YYYY')
}

function taskStatus(task: HogTaskApi, live: ReadonlySet<string>, state: TaskHistory | undefined): string {
    const fromProposal = proposalStatus(task, proposalOf(task, state))
    if (fromProposal) {
        return fromProposal
    }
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

function proposalLine(
    status: string,
    proposal: HogGoalProposalApi | undefined,
    carded: boolean
): { state: string; rest: string } | undefined {
    if (status === 'Live') {
        return { state: proposal?.live_at ? `Live since ${liveDate(proposal.live_at)}` : status, rest: '' }
    }
    if (status === 'Not finished') {
        const reason = carded ? '' : (proposal?.build_result?.reason ?? '')
        return { state: reason ? `${status}.` : status, rest: reason }
    }
    return status === 'Ready for review' || status === 'Closed' ? { state: status, rest: '' } : undefined
}

function detail(task: HogTaskApi, status: string): string {
    if (status === 'Stopped') {
        return 'You stopped this task'
    }
    if (status === 'Needs you' && task.input_question) {
        return status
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
    'Ready for review': 'NeedsYou',
    'Not finished': 'Failed',
    Live: 'Done',
    Closed: 'Stopped',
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
    const summary = [
        'Failed',
        'Not finished',
        'Needs you',
        'Ready for review',
        'Working',
        'In progress',
        'Queued',
        'Stopped',
        'Closed',
        'Done',
        'Live',
    ]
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
                tasks.map((task, index) => {
                    const status = statuses[index]
                    const proposal = proposalOf(task, state)
                    const pullRequest = proposal?.build_result?.pr_url
                    const line = proposalLine(status, proposal, retryAsked(proposal, state))
                    return (
                        <div className="HogsChatTasks__row" key={task.id}>
                            <HogTaskMark state={markState[status] ?? 'Todo'} />
                            <LinkPrimitive className="HogsChatTasks__open" to={hogUrl(hog, 'tasks', task.id)}>
                                <strong>{stripMarkdown(task.title || 'Untitled task')}</strong>
                            </LinkPrimitive>
                            {line && <span className="HogsChatTasks__state">{line.state}</span>}
                            <span className="HogsChatTasks__detail">
                                {stripMarkdown(line ? line.rest : detail(task, status))}
                            </span>
                            {pullRequest && (
                                <Link
                                    className="HogsChatTasks__pull"
                                    to={pullRequest}
                                    target="_blank"
                                    data-attr="hogs-chat-task-pull-request"
                                >
                                    Pull request
                                </Link>
                            )}
                            {!line && <small>{elapsed(task, status)}</small>}
                            <IconArrowUpRight />
                        </div>
                    )
                })}
        </div>
    )
}
