import './meepWorkspace.scss'
import './hogWork.scss'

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

import { dayjs } from 'lib/dayjs'
import { Link } from 'lib/lemon-ui/Link'

import { HogFloat } from './HogFloat'
import { HogLoading } from './HogLoading'
import { hogUrl } from './hogSections'
import { HogTaskMark } from './HogTaskMark'
import {
    Column,
    WorkProps,
    WorkTask,
    columns,
    groupedReviews,
    reportThreads,
    useWorkState,
    variantName,
    visibleTask,
} from './hogWorkState'
import { HogTaskDetail, NewHogTask } from './HogWorkTask'
import { HogThreadDetail } from './HogWorkThread'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'

export { HogRoutines } from './HogWorkRoutines'

const groupOrder: Column[] = ['NeedsYou', 'InProgress', 'Todo', 'Done']

function TaskRow({
    task,
    onOpen,
    properties,
    subtasks = 0,
}: {
    task: WorkTask
    onOpen: () => void
    properties: string[]
    subtasks?: number
}): JSX.Element {
    return (
        <button
            type="button"
            className="MeepWorkRow"
            draggable
            onDragStart={(event) => event.dataTransfer.setData('application/x-meep-task', task.id)}
            onClick={onOpen}
        >
            <HogTaskMark state={task.column} />
            <strong className="flex-1">
                {task.parent && (
                    <span className="MeepSubtaskMark" title="Subtask">
                        ↳{' '}
                    </span>
                )}
                {task.title}
            </strong>
            <span className="MeepWorkRow__meta">
                {subtasks > 0 && (
                    <small>
                        {subtasks} {subtasks === 1 ? 'subtask' : 'subtasks'}
                    </small>
                )}
                {properties.includes('Source') && task.origin?.label && <small>{task.origin.label}</small>}
                {task.column === 'InProgress' && <small>Working</small>}
                {task.queued && task.column === 'Todo' && <small>Queued</small>}
                {properties.includes('Model') && task.model && (
                    <span className="MeepModelMark" title={task.model} aria-label={task.model}>
                        <IconSparkles />
                    </span>
                )}
                {properties.includes('Date') && <small>{dayjs(task.updated_at).fromNow()}</small>}
            </span>
        </button>
    )
}
export function HogBoard(props: WorkProps): JSX.Element {
    const state = useWorkState(props.project, props.hog)
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const toolbar = useHogHeaderActions()
    const [board, setBoard] = useState(false)
    const [source, setSource] = useState(false)
    const [order, setOrder] = useState('Updated')
    const [properties, setProperties] = useState(['Source', 'Model', 'Date'])
    if (!state) {
        return <HogLoading label="Loading tasks…" />
    }
    if (props.item === 'new' || props.item === 'new-running') {
        return <NewHogTask {...props} />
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
            <section className="MeepWorkZero">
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
        <div className="MeepTaskTools">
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
                <PopoverContent align="end" className="MeepTaskDisplay">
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
            <div className={board ? 'MeepWorkBoard' : 'space-y-3'}>
                {groups.map((title) => {
                    const rows = tasks.filter((t) => group(t) === title)
                    const column = groupOrder.find((c) => columns[c] === title)
                    return (
                        <details
                            key={title}
                            open={board || source || title !== columns.Done || tasks.every((t) => t.column === 'Done')}
                            className="MeepWorkGroup"
                            data-empty={rows.length === 0 || undefined}
                            onDragOver={(e) => {
                                if (!source || board) {
                                    e.preventDefault()
                                }
                            }}
                            onDrop={(e) => {
                                e.preventDefault()
                                const task = tasks.find(
                                    (t) => t.id === e.dataTransfer.getData('application/x-meep-task')
                                )
                                const column = (Object.keys(columns) as Column[]).find((c) => columns[c] === title)
                                if (!busy && task && column && task.column !== column) {
                                    void run({ kind: 'MoveTask', task: task.id, column })
                                }
                            }}
                        >
                            <summary
                                className="MeepWorkGroup__heading"
                                onClick={board ? (event) => event.preventDefault() : undefined}
                            >
                                <IconChevronRight className="MeepGroupChevron" />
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
                                        onOpen={() => props.onItem(t.id)}
                                    />
                                ))
                            ) : (
                                <p className="MeepWorkEmpty">{column === 'Todo' ? 'Nothing queued' : 'No tasks'}</p>
                            )}
                        </details>
                    )
                })}
            </div>
        </section>
    )
}
export function HogNeeds(props: WorkProps): JSX.Element {
    const state = useWorkState(props.project, props.hog)
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    if (!state) {
        return <HogLoading label="Loading reviews…" />
    }
    const tasks = (state.tasks ?? []).filter(
        (t) => t.column === 'NeedsYou' && (t.assignment !== 'ChatAnswer' || !!t.action)
    )
    const threads = state.threads.filter(
        (t) => typeof t.state === 'object' && t.state.NeedsYou && !state.archived_threads?.includes(t.id)
    )
    const task = tasks.find((t) => t.id === props.item)
    const thread = threads.find((t) => t.id === props.item)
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
            {!tasks.length && !threads.length && (
                <div className="MeepWorkZero">
                    <HogFloat size={112} />
                    <h3>All caught up</h3>
                    <p>Nothing needs you right now.</p>
                </div>
            )}
            {error && <p role="alert">{error}</p>}
            {groupedReviews(tasks).map(({ kind, title, tasks: attempts }, i, groups) => {
                const latest = attempts[0]
                const open = (): void => {
                    if (latest.assignment === 'ChatAnswer') {
                        router.actions.push(hogUrl(props.hog))
                    } else {
                        props.onItem(latest.id)
                    }
                }
                const act = async (dismiss = false): Promise<void> => {
                    if (
                        kind === 'Questions' ||
                        (kind === 'Failed runs' && variantName(latest.assignment) === 'Routine' && !dismiss)
                    ) {
                        open()
                        return
                    }
                    for (const task of kind === 'Failed runs' ? attempts : [latest]) {
                        const review = { task: task.id, expected_review: task.review_version }
                        const retry = kind === 'Failed runs' && task === latest && !dismiss
                        if (
                            !(await run(
                                retry
                                    ? { kind: 'SendBack', ...review, note: '' }
                                    : {
                                          kind: 'Approve',
                                          ...review,
                                          edited_draft: null,
                                          always: false,
                                          rule_id: crypto.randomUUID(),
                                      }
                            ))
                        ) {
                            break
                        }
                    }
                }
                const action =
                    kind === 'Questions'
                        ? 'Reply'
                        : kind === 'Failed runs'
                          ? variantName(latest.assignment) === 'Routine'
                              ? 'See why'
                              : 'Try again'
                          : latest.review_before_start
                            ? 'Approve start'
                            : latest.action?.label || 'Mark done'
                return (
                    <div key={latest.id}>
                        {groups[i - 1]?.kind !== kind && (
                            <h4 className="MeepWorkReviewTitle">
                                {kind} · {groups.filter((g) => g.kind === kind).length}
                            </h4>
                        )}
                        <div className="MeepWorkReview">
                            <span className="MeepReportIcon">
                                {kind === 'Questions' ? (
                                    <IconMessage />
                                ) : kind === 'Failed runs' ? (
                                    <IconWarning />
                                ) : (
                                    <IconFlag />
                                )}
                            </span>
                            <button type="button" className="MeepDetailRow" onClick={open}>
                                <strong>{title}</strong>
                                <small>{latest.input_question || latest.result || latest.draft}</small>
                                {attempts.length > 1 && <small>{attempts.length} attempts</small>}
                            </button>
                            {kind === 'Failed runs' && (
                                <Button size="sm" disabled={busy} onClick={() => void act(true)}>
                                    Dismiss
                                </Button>
                            )}
                            <Button size="sm" variant="outline" disabled={busy} onClick={() => void act()}>
                                {action}
                            </Button>
                        </div>
                    </div>
                )
            })}
            {threads.length > 0 && <h4 className="MeepWorkReviewTitle">Decisions · {threads.length}</h4>}
            {threads.map((t) => (
                <div key={t.id} className="MeepWorkReview">
                    <span className="MeepReportIcon">
                        <IconFlag />
                    </span>
                    <button type="button" className="MeepDetailRow" onClick={() => props.onItem(t.id)}>
                        <strong>{t.subject || t.summary}</strong>
                        <small>{typeof t.state === 'object' && t.state.NeedsYou?.reason}</small>
                    </button>
                    <Button size="sm" variant="outline" onClick={() => props.onItem(t.id)}>
                        Decide
                    </Button>
                </div>
            ))}
        </section>
    )
}
export function HogInbox(props: WorkProps): JSX.Element {
    const state = useWorkState(props.project, props.hog)
    if (!state) {
        return <HogLoading label="Loading inbox…" />
    }
    const reports = reportThreads(state)
    const thread = reports.find((t) => t.id === props.item)
    if (thread) {
        return <HogThreadDetail key={thread.id} {...props} thread={thread} />
    }
    const unopened = (state.scouts ?? [])
        .flatMap((s) => s.reports ?? [])
        .filter((f) => !state.threads.some((t) => t.report_sources?.external?.id === f.id))
        .sort((a, b) => b.filed_at.localeCompare(a.filed_at))
    const rows = (closed: boolean): JSX.Element[] =>
        reports
            .filter((t) => !!t.report_sources?.verdict === closed)
            .map((t) => (
                <button type="button" key={t.id} className="MeepReportRow" onClick={() => props.onItem(t.id)}>
                    <span className="MeepReportIcon" data-unseen={t.unseen}>
                        <IconNewspaper />
                    </span>
                    <span className="MeepReportText">
                        <strong>{t.subject}</strong>
                        <small>{t.report_sources?.verdict?.outcome ?? t.summary}</small>
                    </span>
                    {t.report_sources?.priority && <Badge>{t.report_sources.priority}</Badge>}
                    <small>{dayjs(t.updated_at).fromNow()}</small>
                    <IconChevronRight />
                </button>
            ))
    return (
        <section>
            {!reports.length && !unopened.length && (
                <div className="MeepWorkZero">
                    <h3>Waiting for the first report</h3>
                    <p>Agents send their reports here.</p>
                    <Link to={hogUrl(props.hog, 'sources')}>Add source</Link>
                </div>
            )}
            {unopened.map((f) => (
                <Link key={f.id} className="MeepReportRow" to={`/project/${props.project}/inbox/reports/${f.id}`}>
                    <span className="MeepReportIcon">
                        <IconNewspaper />
                    </span>
                    <span className="MeepReportText">
                        <strong>{f.title}</strong>
                        <small>{f.summary}</small>
                    </span>
                    <small>{dayjs(f.filed_at).fromNow()}</small>
                    <IconChevronRight />
                </Link>
            ))}
            {rows(false)}
            {rows(true).length > 0 && (
                <Collapsible variant="folder">
                    <CollapsibleTrigger>{rows(true).length} resolved or dismissed</CollapsibleTrigger>
                    <CollapsibleContent>{rows(true)}</CollapsibleContent>
                </Collapsible>
            )}
        </section>
    )
}
export function HogActivity({ project, hog }: WorkProps): JSX.Element {
    const entries = useWorkState(project, hog)?.activity ?? []
    return (
        <section>
            {entries.length ? (
                entries
                    .slice()
                    .reverse()
                    .map((entry, i) => (
                        <div key={i} className="border-b py-2">
                            {entry.text} <small>{new Date(entry.at).toLocaleString()}</small>
                        </div>
                    ))
            ) : (
                <p>No activity yet.</p>
            )}
        </section>
    )
}
