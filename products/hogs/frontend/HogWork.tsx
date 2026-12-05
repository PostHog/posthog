import './hogsWorkspace.scss'
import './hogWork.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'
import { createPortal } from 'react-dom'

import {
    IconChevronDown,
    IconChevronRight,
    IconColumns,
    IconFilter,
    IconFlag,
    IconMessage,
    IconWarning,
    IconList,
    IconNewspaper,
    IconPlus,
    IconSparkles,
    IconStopFilled,
} from '@posthog/icons'
import {
    Badge,
    Button,
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
    Popover,
    PopoverContent,
    PopoverTrigger,
} from '@posthog/quill'

import { useLocalStorage } from 'lib/hooks/useLocalStorage'
import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'
import { userLogic } from 'scenes/userLogic'

import { HogFloat } from './HogFloat'
import { HogListSkeleton } from './HogListSkeleton'
import { HogNotFound } from './HogNotFound'
import { hogUrl } from './hogSections'
import { HogTaskMark } from './HogTaskMark'
import { HogTime } from './HogTime'
import {
    Column,
    WorkProps,
    WorkTask,
    columns,
    groupedReviews,
    reportThreads,
    reviewThreads,
    selectedReviewThread,
    unopenedScoutReports,
    useLiveTasks,
    useWorkState,
    variantName,
    visibleTask,
} from './hogWorkState'
import { HogTaskDetail, NewHogTask } from './HogWorkTask'
import { HogThreadDetail } from './HogWorkThread'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'

const groupOrder: Column[] = ['NeedsYou', 'InProgress', 'Todo', 'Done']

function TaskRow({
    task,
    onOpen,
    properties,
    subtasks = 0,
    working,
}: {
    task: WorkTask
    onOpen: () => void
    properties: string[]
    subtasks?: number
    working: boolean
}): JSX.Element {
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
                {properties.includes('Source') && task.origin?.label && <small>{task.origin.label}</small>}
                {working && <small>Working</small>}
                {task.queued && task.column === 'Todo' && <small>Queued</small>}
                {properties.includes('Model') && task.model && (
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
export function HogBoard(props: WorkProps): JSX.Element {
    const state = useWorkState(props.project, props.hog)
    const liveTasks = useLiveTasks(props.project, props.hog)
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const toolbar = useHogHeaderActions()
    const { user } = useValues(userLogic)
    const [board, setBoard] = useLocalStorage<boolean>(`hogs.tasks.board.${user?.uuid ?? 'anonymous'}`, false)
    const [source, setSource] = useState(false)
    const [order, setOrder] = useState('Updated')
    const [properties, setProperties] = useState(['Source', 'Model', 'Date'])
    if (!state) {
        return <HogListSkeleton label="Loading tasks" />
    }
    if (props.item === 'new' || props.item === 'new-running') {
        return <NewHogTask {...props} />
    }
    const unknownItem = !!props.item && !(state.tasks ?? []).some((t) => t.id === props.item)
    if (unknownItem) {
        return (
            <HogNotFound
                title="Task not found"
                description="It may have been deleted, or the link is out of date."
                action="Back to tasks"
                onAction={() => props.onItem(null)}
            />
        )
    }
    const tasks = (state.tasks ?? [])
        .filter(visibleTask)
        .sort((a, b) =>
            order === 'Title'
                ? a.title.localeCompare(b.title)
                : order === 'Created'
                  ? b.created_at.localeCompare(a.created_at)
                  : b.updated_at.localeCompare(a.updated_at)
        )
    if (!tasks.length) {
        return (
            <section className="HogsWorkZero">
                <HogFloat size={112} />
                <h3>No tasks yet</h3>
                <p>Give the agent something to work on, or queue it for later.</p>
                <Button variant="outline" onClick={() => props.onItem('new')}>
                    <IconPlus />
                    New task
                </Button>
            </section>
        )
    }
    const childCounts = new Map<string, number>()
    for (const t of tasks) {
        if (t.parent) {
            childCounts.set(t.parent, (childCounts.get(t.parent) ?? 0) + 1)
        }
    }
    const selected = tasks.find((t) => t.id === props.item)
    if (selected) {
        return <HogTaskDetail key={selected.id} {...props} task={selected} />
    }
    const group = (t: WorkTask): string =>
        source && !board ? t.origin?.label || variantName(t.added_by) : columns[t.column]
    const groups = board
        ? Object.values(columns)
        : source
          ? [...new Set(tasks.map(group))]
          : groupOrder.filter((c) => c === 'Todo' || tasks.some((task) => task.column === c)).map((c) => columns[c])
    const actions = (
        <div className="HogsTaskTools">
            <Button size="icon-sm" aria-label="List view" aria-pressed={!board} onClick={() => setBoard(false)}>
                <IconList />
            </Button>
            <Button size="icon-sm" aria-label="Board view" aria-pressed={board} onClick={() => setBoard(true)}>
                <IconColumns />
            </Button>
            <Popover>
                <PopoverTrigger render={<Button size="sm" aria-label="Display" />}>
                    <IconFilter />
                    <IconChevronDown />
                </PopoverTrigger>
                <PopoverContent align="end" className="HogsTaskDisplay">
                    <label>
                        Group by{' '}
                        <select
                            value={source ? 'Source' : 'Status'}
                            disabled={board}
                            onChange={(e) => setSource(e.target.value === 'Source')}
                        >
                            <option>Status</option>
                            <option>Source</option>
                        </select>
                    </label>
                    <label>
                        Order by{' '}
                        <select value={order} onChange={(e) => setOrder(e.target.value)}>
                            {['Updated', 'Created', 'Title'].map((v) => (
                                <option key={v}>{v}</option>
                            ))}
                        </select>
                    </label>
                    {['Source', 'Model', 'Date'].map((p) => (
                        <label key={p}>
                            <input
                                type="checkbox"
                                checked={properties.includes(p)}
                                onChange={() =>
                                    setProperties((prev) =>
                                        prev.includes(p) ? prev.filter((x) => x !== p) : [...prev, p]
                                    )
                                }
                            />{' '}
                            {p}
                        </label>
                    ))}
                </PopoverContent>
            </Popover>
        </div>
    )
    return (
        <section>
            {toolbar ? createPortal(actions, toolbar) : actions}
            {error && <p role="alert">{error}</p>}
            <div className={board ? 'HogsWorkBoard' : 'space-y-3'}>
                {groups.map((title) => {
                    const rows = tasks.filter((t) => group(t) === title)
                    const column = groupOrder.find((c) => columns[c] === title)
                    return (
                        <details
                            key={title}
                            open={board || source || title !== columns.Done || tasks.every((t) => t.column === 'Done')}
                            className="HogsWorkGroup"
                            data-empty={rows.length === 0 || undefined}
                            onDragOver={(e) => {
                                if (!source || board) {
                                    e.preventDefault()
                                }
                            }}
                            onDrop={(e) => {
                                e.preventDefault()
                                const task = tasks.find(
                                    (t) => t.id === e.dataTransfer.getData('application/x-hogs-task')
                                )
                                const column = (Object.keys(columns) as Column[]).find((c) => columns[c] === title)
                                if (!busy && task && column && task.column !== column) {
                                    void run({ kind: 'MoveTask', task: task.id, column })
                                }
                            }}
                        >
                            <summary
                                className="HogsWorkGroup__heading"
                                onClick={board ? (event) => event.preventDefault() : undefined}
                            >
                                <IconChevronRight className="HogsGroupChevron" />
                                {column && <HogTaskMark state={column} />}
                                {title} <small>{rows.length}</small>
                                {(column === 'InProgress' || column === 'Todo') && (
                                    <Button
                                        size="icon-xs"
                                        variant="default"
                                        aria-label={`New task in ${title}`}
                                        onClick={(event) => {
                                            event.preventDefault()
                                            props.onItem(column === 'InProgress' ? 'new-running' : 'new')
                                        }}
                                    >
                                        <IconPlus />
                                    </Button>
                                )}
                            </summary>
                            {rows.length ? (
                                rows.map((t) => (
                                    <TaskRow
                                        key={t.id}
                                        task={t}
                                        subtasks={childCounts.get(t.id)}
                                        properties={properties}
                                        working={liveTasks.has(t.id)}
                                        onOpen={() => props.onItem(t.id)}
                                    />
                                ))
                            ) : (
                                <p className="HogsWorkEmpty">{column === 'Todo' ? 'Nothing queued' : 'No tasks'}</p>
                            )}
                        </details>
                    )
                })}
            </div>
        </section>
    )
}
function NeedsRow(props: {
    icon: JSX.Element
    tone?: 'danger'
    title: string
    detail?: string | null
    meta?: string
    time?: string
    onOpen: () => void
}): JSX.Element {
    return (
        <button type="button" className="HogsNeedsRow" data-tone={props.tone} onClick={props.onOpen}>
            <span className="HogsNeedsRow__icon">{props.icon}</span>
            <span className="HogsNeedsRow__text">
                <strong>{props.title}</strong>
                {props.detail && <small>{props.detail}</small>}
            </span>
            <span className="HogsNeedsRow__meta">
                {props.meta && <small>{props.meta}</small>}
                {props.time && (
                    <time dateTime={props.time}>
                        <HogTime time={props.time} popover={false} />
                    </time>
                )}
                <IconChevronRight />
            </span>
        </button>
    )
}
export function HogNeeds(props: WorkProps): JSX.Element {
    const state = useWorkState(props.project, props.hog)
    if (!state) {
        return <HogListSkeleton label="Loading reviews" />
    }
    const reviews = groupedReviews(state)
    const threads = reviewThreads(state)
    const task = reviews.flatMap((group) => group.tasks).find((task) => task.id === props.item)
    const thread = selectedReviewThread(state, props.item)
    if (task) {
        return task.assignment === 'ChatAnswer' ? (
            <Link to={hogUrl(props.hog)}>Reply in chat</Link>
        ) : (
            <HogTaskDetail key={task.id} {...props} task={task} />
        )
    }
    if (thread) {
        return <HogThreadDetail key={thread.id} {...props} thread={thread} />
    }
    return (
        <section>
            {!reviews.length && !threads.length && (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>All caught up</h3>
                    <p>Nothing needs you right now.</p>
                </div>
            )}
            {reviews.map(({ kind, title, tasks: attempts }, i, groups) => {
                const latest = attempts[0]
                return (
                    <div key={latest.id}>
                        {groups[i - 1]?.kind !== kind && (
                            <h4 className="HogsWorkReviewTitle">
                                {kind} · {groups.filter((g) => g.kind === kind).length}
                            </h4>
                        )}
                        <NeedsRow
                            icon={
                                kind === 'Questions' ? (
                                    <IconMessage />
                                ) : kind === 'Failed runs' ? (
                                    <IconWarning />
                                ) : kind === 'Stopped runs' ? (
                                    <IconStopFilled />
                                ) : (
                                    <IconFlag />
                                )
                            }
                            tone={kind === 'Failed runs' ? 'danger' : undefined}
                            title={title}
                            detail={latest.input_question || latest.result || latest.draft || latest.instructions}
                            meta={attempts.length > 1 ? `${attempts.length} attempts` : undefined}
                            time={latest.updated_at}
                            onOpen={() =>
                                latest.assignment === 'ChatAnswer'
                                    ? router.actions.push(hogUrl(props.hog))
                                    : props.onItem(latest.id)
                            }
                        />
                    </div>
                )
            })}
            {threads.length > 0 && <h4 className="HogsWorkReviewTitle">Decisions · {threads.length}</h4>}
            {threads.map((t) => (
                <NeedsRow
                    key={t.id}
                    icon={<IconFlag />}
                    title={t.subject || t.summary}
                    detail={typeof t.state === 'object' ? t.state.NeedsYou?.reason : undefined}
                    time={t.updated_at}
                    onOpen={() => props.onItem(t.id)}
                />
            ))}
        </section>
    )
}
export function HogInbox(props: WorkProps): JSX.Element {
    const state = useWorkState(props.project, props.hog)
    if (!state) {
        return <HogListSkeleton label="Loading inbox" />
    }
    const reports = reportThreads(state)
    const thread = reports.find((t) => t.id === props.item)
    if (thread) {
        return <HogThreadDetail key={thread.id} {...props} thread={thread} />
    }
    const unopened = unopenedScoutReports(state).sort((a, b) => b.filed_at.localeCompare(a.filed_at))
    const rows = (closed: boolean): JSX.Element[] =>
        reports
            .filter((t) => !!t.report_sources?.verdict === closed)
            .map((t) => (
                <button type="button" key={t.id} className="HogsReportRow" onClick={() => props.onItem(t.id)}>
                    <span className="HogsReportIcon" data-unseen={t.unseen}>
                        <IconNewspaper />
                    </span>
                    <span className="HogsReportText">
                        <strong>{t.subject}</strong>
                        <small>{t.report_sources?.verdict?.outcome ?? t.summary}</small>
                    </span>
                    {t.report_sources?.priority && <Badge>{t.report_sources.priority}</Badge>}
                    <small>
                        <HogTime time={t.updated_at} popover={false} />
                    </small>
                    <IconChevronRight />
                </button>
            ))
    const closedRows = rows(true)
    return (
        <section>
            {!reports.length && !unopened.length && (
                <div className="HogsWorkZero">
                    <HogFloat size={112} />
                    <h3>Waiting for the first report</h3>
                    <p>Agents send their reports here.</p>
                    <Button
                        variant="outline"
                        nativeButton={false}
                        render={<LinkPrimitive to={hogUrl(props.hog, 'sources')} />}
                    >
                        <IconPlus />
                        Add source
                    </Button>
                </div>
            )}
            {unopened.map((f) => (
                <Link key={f.id} className="HogsReportRow" to={`/project/${props.project}/inbox/reports/${f.id}`}>
                    <span className="HogsReportIcon">
                        <IconNewspaper />
                    </span>
                    <span className="HogsReportText">
                        <strong>{f.title}</strong>
                        <small>{f.summary}</small>
                    </span>
                    <small>
                        <HogTime time={f.filed_at} popover={false} />
                    </small>
                    <IconChevronRight />
                </Link>
            ))}
            {rows(false)}
            {closedRows.length > 0 && (
                <Collapsible variant="folder">
                    <CollapsibleTrigger>{closedRows.length} resolved or dismissed</CollapsibleTrigger>
                    <CollapsibleContent>{closedRows}</CollapsibleContent>
                </Collapsible>
            )}
        </section>
    )
}
