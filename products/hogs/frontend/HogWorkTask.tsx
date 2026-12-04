import './hogWork.scss'
import './chatResources.scss'

import { router } from 'kea-router'
import Papa from 'papaparse'
import { useEffect, useLayoutEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronDown, IconDocument, IconMessage, IconPlus, IconStopFilled, IconTrash } from '@posthog/icons'
import {
    Button,
    Chip,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuRadioGroup,
    DropdownMenuRadioItem,
    DropdownMenuTrigger,
    Textarea,
} from '@posthog/quill'

import api from 'lib/api'
import { useEventListener } from 'lib/hooks/useEventListener'
import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'
import { LinkPrimitive } from 'lib/lemon-ui/Link'

import { QuillAssistantBubble, QuillHumanBubble } from 'products/posthog_ai/frontend/api/primitives'

import { ChatAttachment, uploadChatFile } from './chatFiles'
import { HogComposerFrame } from './HogChatComposer'
import { HogDecisionOption } from './HogDecisionOption'
import { actionName } from './hogRules'
import { hogUrl } from './hogSections'
import { HogTaskMark } from './HogTaskMark'
import { HogTime } from './HogTime'
import { HogTurnWork } from './HogTurnWork'
import { WorkProps, WorkTask, groupedReviews, useWorkRead, useWorkState, variantName } from './hogWorkState'
import { CommandEnvelope, replicaUrl } from './replica'
import { readRunLog, readRunWork } from './runLog'
import { useHogCommand } from './useHogCommand'
import { useHogHeaderActions } from './useHogHeaderActions'
import { useRunStream } from './useRunStream'

interface Models {
    models: { id: string; name: string; supported_efforts: string[] }[]
    selected?: string
}
interface Conversation {
    attempts: {
        id: string
        task_id?: string
        started_at: string
        finished_at?: string | null
        status: string
        logs: string
        reply?: string
        followup?: string
    }[]
}
function topicUrl({ project, hog }: WorkProps): string {
    return `${replicaUrl(project)}/topics/${encodeURIComponent(hog)}`
}

export function NewHogTask(props: WorkProps): JSX.Element {
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const { data: models, error: modelError } = useWorkRead<Models>(topicUrl(props) + '/models/')
    const [brief, setBrief] = useState('')
    const [model, setModel] = useState('')
    const [effort, setEffort] = useState('')
    const [files, setFiles] = useState<ChatAttachment[]>([])
    const [uploading, setUploading] = useState(false)
    const [fileError, setFileError] = useState('')
    const selected = model || models?.selected || ''
    const picker = useRef<HTMLInputElement>(null)
    const field = useRef<HTMLTextAreaElement>(null)
    useEffect(() => {
        field.current?.focus()
    }, [])
    useEventListener('keydown', (event) => {
        if (event.key === 'Escape' && !event.defaultPrevented && !busy) {
            event.preventDefault()
            props.onItem(null)
        }
    })
    const disabled = busy || uploading || (!brief.trim() && !files.length)
    const submit = async (start: boolean): Promise<void> => {
        const id = crypto.randomUUID()
        const text = [brief.trim(), ...files.map((f) => f.text)].filter(Boolean).join('\n\n')
        if (
            await run({
                kind: 'AddConfiguredTask',
                id,
                start,
                title: (brief.trim() || files[0]?.path || 'Task').split('\n')[0].slice(0, 120),
                untitled: true,
                instructions: text,
                model: selected || null,
                reasoning_effort: effort || null,
                billing: 'posthog-gateway',
            })
        ) {
            props.onItem(start ? id : null)
        }
    }
    const running = props.item === 'new-running'
    const modelName = models?.models.find((m) => m.id === selected)?.name ?? 'Default model'
    const efforts = models?.models.find((m) => m.id === selected)?.supported_efforts ?? []
    return (
        <section className="HogsCreateForm">
            <header>
                <h3>New task</h3>
                <p>{running ? 'It starts as soon as you add it.' : 'It waits in To do until you start it.'}</p>
            </header>
            <input
                type="file"
                multiple
                hidden
                ref={picker}
                onChange={async (e) => {
                    const picked = Array.from(e.target.files ?? [])
                    e.target.value = ''
                    setUploading(true)
                    setFileError('')
                    try {
                        for (const file of picked) {
                            const attachment = await uploadChatFile(props.project, props.hog, file)
                            setFiles((prev) => [...prev, attachment])
                        }
                    } catch (err) {
                        setFileError(err instanceof Error ? err.message : 'Could not upload the file.')
                    } finally {
                        setUploading(false)
                    }
                }}
            />
            <HogComposerFrame
                value={brief}
                onChange={setBrief}
                onSubmit={() => void submit(running)}
                placeholder="What should this task do?"
                busy={busy || uploading}
                hasAttachments={files.length > 0}
                submitLabel={running ? 'Start task' : 'Queue task'}
                textAreaRef={field}
                chips={
                    files.length > 0 && (
                        <>
                            {files.map((f) => (
                                <Button
                                    key={f.path}
                                    type="button"
                                    size="sm"
                                    aria-label={`Remove ${f.path}`}
                                    onClick={() => setFiles((prev) => prev.filter((item) => item !== f))}
                                >
                                    {f.path} ×
                                </Button>
                            ))}
                        </>
                    )
                }
                controls={
                    <>
                        <Button
                            type="button"
                            size="icon-sm"
                            aria-label="Attach files"
                            title="Attach files"
                            disabled={uploading || busy}
                            onClick={() => picker.current?.click()}
                        >
                            <IconPlus />
                        </Button>
                        <DropdownMenu>
                            <DropdownMenuTrigger
                                render={
                                    <Button type="button" size="sm" aria-label="Task model" disabled={busy}>
                                        {modelName}
                                        <IconChevronDown />
                                    </Button>
                                }
                            />
                            <DropdownMenuContent side="top" align="start" className="max-h-80 overflow-y-auto">
                                <DropdownMenuRadioGroup
                                    value={selected}
                                    onValueChange={(value) => {
                                        setModel(value)
                                        setEffort('')
                                    }}
                                >
                                    <DropdownMenuRadioItem value="">Default model</DropdownMenuRadioItem>
                                    {models?.models.map((m) => (
                                        <DropdownMenuRadioItem key={m.id} value={m.id}>
                                            {m.name}
                                        </DropdownMenuRadioItem>
                                    ))}
                                </DropdownMenuRadioGroup>
                            </DropdownMenuContent>
                        </DropdownMenu>
                        {efforts.length > 0 && (
                            <DropdownMenu>
                                <DropdownMenuTrigger
                                    render={
                                        <Button type="button" size="sm" aria-label="Reasoning effort" disabled={busy}>
                                            {effort ? `${effort} effort` : 'Default effort'}
                                            <IconChevronDown />
                                        </Button>
                                    }
                                />
                                <DropdownMenuContent side="top" align="start">
                                    <DropdownMenuRadioGroup value={effort} onValueChange={setEffort}>
                                        <DropdownMenuRadioItem value="">Default effort</DropdownMenuRadioItem>
                                        {efforts.map((e) => (
                                            <DropdownMenuRadioItem key={e} value={e}>
                                                {e}
                                            </DropdownMenuRadioItem>
                                        ))}
                                    </DropdownMenuRadioGroup>
                                </DropdownMenuContent>
                            </DropdownMenu>
                        )}
                    </>
                }
            />
            <footer>
                {(error || fileError || modelError) && <p role="alert">{error || fileError || modelError}</p>}
                <Button size="sm" disabled={busy} onClick={() => props.onItem(null)}>
                    <kbd>Esc</kbd> Cancel
                </Button>
                <Button size="sm" disabled={disabled} onClick={() => void submit(!running)}>
                    {running ? 'Queue instead' : 'Start now'}
                </Button>
            </footer>
        </section>
    )
}

function TaskReply({ text }: { text: string }): JSX.Element {
    const blocks = text.split(/(^```[^\n]*\n[\s\S]*?^```[^\n]*$)/gm)
    return (
        <>
            {blocks.map((block, i) => {
                if (!block.trim()) {
                    return null
                }
                const formatted = block.startsWith('```')
                    ? block
                    : block.replace(
                          /^(?:(?:WITH|SELECT)\s+[^\n]*(?:\n(?!\s*$)[^\n]+)+|[\w -]+(?:,[\w -]+){1,}\n(?:[^\n]+,[^\n]+(?:\n|$))+)/gim,
                          (part) => {
                              if (/^(WITH|SELECT)\s/i.test(part)) {
                                  return '\n```sql\n' + part.trimEnd() + '\n```\n'
                              }
                              const parsed = Papa.parse<string[]>(part.trimEnd())
                              if (
                                  parsed.errors.length ||
                                  parsed.data.some((row) => row.length !== parsed.data[0].length)
                              ) {
                                  return part
                              }
                              const rows = parsed.data.map(
                                  (row) => '| ' + row.map((cell) => cell.replaceAll('|', '\\|')).join(' | ') + ' |'
                              )
                              rows.splice(1, 0, '| ' + parsed.data[0].map(() => '---').join(' | ') + ' |')
                              return '\n' + rows.join('\n') + '\n'
                          }
                      )
                return (
                    <LazyLemonMarkdown key={i} disableImages="all" disableMentions>
                        {formatted}
                    </LazyLemonMarkdown>
                )
            })}
        </>
    )
}

const RUNNING = new Set(['queued', 'in_progress', 'started'])

function TaskAttempt({
    project,
    attempt,
    result,
}: {
    project: number
    attempt: Conversation['attempts'][number]
    result?: string
}): JSX.Element {
    const live = !attempt.finished_at && RUNNING.has(attempt.status)
    const streamed = useRunStream(project, live ? attempt.task_id : undefined, live ? attempt.id : undefined)
    const logged = useMemo(() => readRunWork(attempt.logs), [attempt.logs])
    const { messages } = readRunLog(attempt.logs)
    const reply = messages.join('') || attempt.reply
    return (
        <div className="HogsTaskTurn">
            <p className="HogsTaskTurn__meta">
                <span>{attemptLabels[attempt.status] ?? attempt.status.replace(/_/g, ' ')}</span>
                <HogTime time={attempt.started_at} />
            </p>
            <HogTurnWork
                work={live && streamed.items.length ? streamed : logged}
                live={live}
                startedAt={attempt.started_at}
                finishedAt={attempt.finished_at ?? undefined}
            />
            {reply?.trim() && reply.trim() !== result?.trim() && (
                <QuillAssistantBubble>
                    <TaskReply text={reply} />
                </QuillAssistantBubble>
            )}
            {attempt.followup && (
                <QuillAssistantBubble>
                    <TaskReply text={attempt.followup} />
                </QuillAssistantBubble>
            )}
        </div>
    )
}

const attemptLabels: Record<string, string> = {
    completed: 'Completed',
    queued: 'Queued',
    in_progress: 'Running',
    started: 'Running',
    failed: 'Failed',
    cancelled: 'Stopped',
}

export function HogTaskDetail(props: WorkProps & { task: WorkTask }): JSX.Element {
    const { task } = props
    const state = useWorkState(props.project, props.hog)
    const relatives = (state?.tasks ?? []).filter((t) => t.id === task.parent || t.parent === task.id)
    const receipts =
        state?.activity?.filter((e) => e.delivery && typeof e.subject === 'object' && e.subject.Task === task.id) ?? []

    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const [text, setText] = useState('')
    const [draft, setDraft] = useState(task.draft ?? '')
    const [always, setAlways] = useState(false)
    const [failure, setFailure] = useState('')
    const [sending, setSending] = useState(false)
    const [footer, setFooter] = useState<HTMLElement | null>(null)
    useLayoutEffect(() => {
        setFooter(document.getElementById('hogs-task-composer'))
    }, [])
    const base = topicUrl(props) + '/tasks/' + encodeURIComponent(task.id)
    const history = useWorkRead<Conversation>(base + '/conversation/?revision=' + encodeURIComponent(task.updated_at))
    const review = { task: task.id, expected_review: task.review_version }
    const hold = task.column === 'NeedsYou' && !task.input_question
    const question = task.input_question?.trim()
    const stalled = hold && !task.action && !task.review_before_start && task.assignment !== 'Human' && !!task.result
    const earlier = stalled
        ? (groupedReviews(state?.tasks ?? [])
              .find((g) => g.kind === 'Failed runs' && g.tasks.some((t) => t.id === task.id))
              ?.tasks.filter((t) => t.id !== task.id) ?? [])
        : []
    const settle = async (command: CommandEnvelope['command']): Promise<void> => {
        if (!(await run(command))) {
            return
        }
        for (const t of earlier) {
            const done = await run({
                kind: 'Approve',
                task: t.id,
                expected_review: t.review_version,
                edited_draft: null,
                always: false,
                rule_id: crypto.randomUUID(),
            })
            if (!done) {
                return
            }
        }
    }
    const send = async (): Promise<void> => {
        if (!text.trim() || sending) {
            return
        }
        setSending(true)
        setFailure('')
        try {
            if (task.column === 'Todo' && task.queued) {
                if (
                    !(await run({
                        kind: 'StartTaskWithInput',
                        task: task.id,
                        message: text.trim(),
                        model: task.model ?? null,
                    }))
                ) {
                    return
                }
            } else {
                await api.create(base + '/messages/', { text: text.trim() })
            }
            setText('')
            history.reload()
        } catch (err) {
            setFailure(err instanceof Error ? err.message : 'Could not send this message.')
        } finally {
            setSending(false)
        }
    }
    const composer = (
        <div className="HogsSectionComposer HogsChatComposer">
            <HogComposerFrame
                value={text}
                onChange={setText}
                onSubmit={() => void send()}
                busy={sending || busy}
                submitLabel={task.queued && task.column === 'Todo' ? 'Start with message' : 'Send message'}
                placeholder={
                    task.queued && task.column === 'Todo'
                        ? 'Start this task with a message'
                        : question
                          ? 'Answer the agent'
                          : 'Message about this task'
                }
                stop={
                    task.column === 'InProgress' && !text.trim() ? (
                        <Button
                            variant="secondary"
                            size="icon"
                            aria-label="Stop task"
                            title="Stop task"
                            disabled={busy}
                            onClick={() => void run({ kind: 'CancelRun', task: task.id })}
                        >
                            <IconStopFilled className="size-2.5" />
                        </Button>
                    ) : undefined
                }
                chips={
                    <Chip className="max-w-full">
                        <span className="truncate">Task · {task.title}</span>
                    </Chip>
                }
                controls={
                    <>
                        <span className="HogsTaskModel">{task.model || 'Default model'}</span>
                        {hold && !stalled && task.assignment !== 'Human' && (
                            <Button
                                size="sm"
                                disabled={!text.trim() || busy}
                                onClick={async () => {
                                    if (await run({ kind: 'SendBack', ...review, note: text.trim() })) {
                                        setText('')
                                    }
                                }}
                            >
                                Send back
                            </Button>
                        )}
                    </>
                }
            />
        </div>
    )
    const header = useHogHeaderActions()
    const deciding = hold || (task.column === 'Todo' && task.queued)
    const approve = (): Promise<void> =>
        settle({
            kind: 'Approve',
            ...review,
            edited_draft: task.draft ? draft : null,
            always,
            rule_id: crypto.randomUUID(),
        })
    const retry = (): Promise<void> => settle({ kind: 'SendBack', ...review, note: '' })
    const decisionAsk = !hold
        ? 'This task is waiting in To do.'
        : task.action
          ? 'The agent needs your OK before it does this.'
          : task.review_before_start
            ? 'This follow-up starts once you approve it.'
            : stalled
              ? 'The run stopped before it finished.'
              : task.assignment === 'Human'
                ? 'This step is yours. Mark it done when you finish.'
                : 'The agent finished this task and wants you to check it.'
    const decisionOptions: { label: string; hint: string; onClick: () => void }[] = !hold
        ? [
              {
                  label: 'Start now',
                  hint: 'The task skips the queue.',
                  onClick: () => void run({ kind: 'StartTask', task: task.id }),
              },
          ]
        : task.action
          ? [{ label: task.action.label, hint: 'The agent does this now.', onClick: () => void approve() }]
          : task.review_before_start
            ? [
                  { label: 'Approve start', hint: 'The follow-up starts now.', onClick: () => void approve() },
                  ...(task.parent
                      ? [
                            {
                                label: 'Decline',
                                hint: 'The follow-up does not start.',
                                onClick: () => void run({ kind: 'DeclineFollowUp', ...review }),
                            },
                        ]
                      : []),
              ]
            : stalled
              ? [
                    { label: 'Try again', hint: 'The agent runs the task again.', onClick: () => void retry() },
                    {
                        label: 'Dismiss',
                        hint: earlier.length
                            ? `Close this run and ${earlier.length} earlier ${earlier.length === 1 ? 'attempt' : 'attempts'}.`
                            : 'Close this run without trying again.',
                        onClick: () => void approve(),
                    },
                ]
              : [
                    ...(variantName(task.assignment) === 'Routine'
                        ? [{ label: 'Try again', hint: 'The routine runs again.', onClick: () => void retry() }]
                        : []),
                    {
                        label: 'Mark done',
                        hint:
                            task.assignment === 'Human' ? 'The agent continues from here.' : 'The task moves to Done.',
                        onClick: () => void approve(),
                    },
                ]
    return (
        <section className="HogsWorkDetail HogsTaskDetail">
            {header &&
                createPortal(
                    <Button
                        size="icon-sm"
                        aria-label="Delete task"
                        title="Delete task"
                        disabled={busy}
                        onClick={async () => {
                            if (
                                window.confirm('Delete this task?') &&
                                (await run({ kind: 'DeleteTask', task: task.id }))
                            ) {
                                props.onItem(null)
                            }
                        }}
                    >
                        <IconTrash />
                    </Button>,
                    header
                )}
            <div className="HogsTaskTurn">
                <QuillHumanBubble>
                    <LazyLemonMarkdown disableImages="all" disableMentions>
                        {task.instructions || task.title}
                    </LazyLemonMarkdown>
                </QuillHumanBubble>
                <p className="HogsTaskTurn__meta HogsTaskTurn__meta--end">
                    <HogTime time={task.created_at} />
                </p>
            </div>
            {history.data?.attempts.map((attempt) => (
                <TaskAttempt key={attempt.id} project={props.project} attempt={attempt} result={task.result} />
            ))}
            {task.result && (
                <QuillAssistantBubble>
                    <TaskReply text={task.result} />
                </QuillAssistantBubble>
            )}
            {(relatives.length > 0 || !!task.files?.length) && (
                <ul className="HogsChatResource" aria-label="Related work">
                    {relatives.map((t) => (
                        <li key={t.id}>
                            <LinkPrimitive
                                to={hogUrl(
                                    props.hog,
                                    t.assignment === 'ChatAnswer' ? 'chat' : 'tasks',
                                    t.assignment === 'ChatAnswer' ? t.from_thread : t.id
                                )}
                            >
                                <HogTaskMark state={t.column} />
                                <span className="HogsChatResource__type">
                                    {t.id === task.parent ? 'Parent task' : 'Subtask'}
                                </span>
                                <span className="HogsChatResource__text">{t.title}</span>
                            </LinkPrimitive>
                        </li>
                    ))}
                    {task.files?.map((file) => (
                        <li key={file}>
                            <LinkPrimitive to={hogUrl(props.hog, 'files', file)}>
                                <IconDocument />
                                <span className="HogsChatResource__type">File</span>
                                <span className="HogsChatResource__text">{file.split('/').at(-1)}</span>
                            </LinkPrimitive>
                        </li>
                    ))}
                </ul>
            )}
            {receipts.map((receipt) => (
                <p key={receipt.delivery} className="HogsTaskNote">
                    {receipt.text} <HogTime time={receipt.at} />
                </p>
            ))}
            {question && (
                <>
                    {question !== task.result?.trim() && (
                        <QuillAssistantBubble>
                            <TaskReply text={question} />
                        </QuillAssistantBubble>
                    )}
                    <p className="HogsTaskHint">
                        <IconMessage />
                        The agent is waiting for your answer. Reply in the message box below.
                    </p>
                </>
            )}
            {deciding && (
                <section className="HogsDecision" aria-label="Your call">
                    <span className="HogsDecision__eyebrow">Your call</span>
                    <p className="HogsDecision__question">{decisionAsk}</p>
                    {task.draft && hold && (
                        <Textarea
                            aria-label="Draft for your review"
                            value={draft}
                            onChange={(e) => setDraft(e.target.value)}
                        />
                    )}
                    {hold && task.action && (
                        <label className="HogsDecision__always">
                            <input
                                type="checkbox"
                                data-attr="hogs-task-always-allow"
                                checked={always}
                                onChange={(e) => setAlways(e.target.checked)}
                            />
                            <span>
                                Always allow {actionName(task.action.kind)}
                                <small>Adds a rule for every action of this kind in this Hog, not just this one.</small>
                            </span>
                        </label>
                    )}
                    <div className="HogsDecision__options">
                        {decisionOptions.map((option) => (
                            <HogDecisionOption key={option.label} {...option} disabled={busy} />
                        ))}
                    </div>
                </section>
            )}
            {task.draft && !hold && (
                <QuillAssistantBubble>
                    <TaskReply text={task.draft} />
                </QuillAssistantBubble>
            )}
            {!!task.suggestions?.length && (
                <div className="HogsTaskDecision">
                    <p className="HogsTaskDecision__label">Suggested next steps</p>
                    {task.suggestions.map((title) => (
                        <div key={title} className="HogsWorkReview">
                            <span className="flex-1">{title}</span>
                            <Button
                                size="sm"
                                disabled={busy}
                                onClick={async () => {
                                    if (
                                        await run({
                                            kind: 'Chat',
                                            message_id: crypto.randomUUID(),
                                            task_id: crypto.randomUUID(),
                                            text: `Follow up on “${task.title}”: ${title}`,
                                        })
                                    ) {
                                        router.actions.push(hogUrl(props.hog))
                                    }
                                }}
                            >
                                Ask the agent
                            </Button>
                        </div>
                    ))}
                </div>
            )}
            {footer ? createPortal(composer, footer) : composer}
            {(error || failure || history.error) && <p role="alert">{error || failure || history.error}</p>}
        </section>
    )
}
