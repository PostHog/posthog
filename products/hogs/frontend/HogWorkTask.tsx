import './hogWork.scss'
import './chatResources.scss'

import { useValues } from 'kea'
import { router } from 'kea-router'
import Papa from 'papaparse'
import { useEffect, useMemo, useRef, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconDocument, IconMessage, IconPlus, IconStopFilled, IconTrash } from '@posthog/icons'
import {
    AlertDialog,
    AlertDialogClose,
    AlertDialogContent,
    AlertDialogDescription,
    AlertDialogFooter,
    AlertDialogHeader,
    AlertDialogTitle,
    Button,
    Callout,
    CalloutActions,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    Chip,
    Textarea,
} from '@posthog/quill'

import api from 'lib/api'
import { useEventListener } from 'lib/hooks/useEventListener'
import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { stripMarkdown } from 'lib/utils/markdown'

import { modelCatalogueLogic } from 'products/posthog_ai/frontend/api/logics'
import { QuillAssistantBubble, QuillHumanBubble } from 'products/posthog_ai/frontend/api/primitives'
import type { ModelChoiceApi } from 'products/tasks/frontend/generated/api.schemas'

import { ChatAttachment } from './ChatAttachment'
import { type ChatAttachment as ChatAttachmentFile, uploadChatFile } from './chatFiles'
import { splitUserText } from './chatMarkdown'
import { HogAttachmentChip } from './HogAttachmentChip'
import { HogComposerFrame } from './HogChatComposer'
import { HogDecisionOption } from './HogDecisionOption'
import { HogModelChoice, type HogModelSelection, useResolvedHogModel } from './HogModelChoice'
import { actionName } from './hogRules'
import { hogUrl } from './hogSections'
import { HogTaskMark } from './HogTaskMark'
import { HogTime } from './HogTime'
import { HogTranscriptSkeleton } from './HogTranscriptSkeleton'
import { HogTurnWork } from './HogTurnWork'
import {
    WorkProps,
    WorkTask,
    groupedReviews,
    heldOutcome,
    movedByPerson,
    useLiveTasks,
    useWorkRead,
    useWorkState,
    variantName,
} from './hogWorkState'
import { CommandEnvelope, failureMessage, replicaUrl, sentText } from './replica'
import { type RunMessage, readRunLog, readRunWork } from './runLog'
import { useHogCommand } from './useHogCommand'
import { useHogComposerSlot, useHogHeaderActions } from './useHogHeaderActions'
import { useRunStream } from './useRunStream'

interface Models {
    models: ModelChoiceApi[]
    selected: string | null
    effort: string | null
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
        followup_text?: string | null
    }[]
}
function topicUrl({ project, hog }: WorkProps): string {
    return `${replicaUrl(project)}/topics/${encodeURIComponent(hog)}`
}

export function NewHogTask(props: WorkProps): JSX.Element {
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const models = useWorkRead<Models>(topicUrl(props) + '/models/')
    const [brief, setBrief] = useState('')
    const [choice, setChoice] = useState<HogModelSelection>({ model: null, effort: null })
    const [files, setFiles] = useState<ChatAttachmentFile[]>([])
    const [uploading, setUploading] = useState(false)
    const [fileError, setFileError] = useState('')
    const preferred = { model: models.data?.selected ?? null, effort: models.data?.effort ?? null }
    const resolved = useResolvedHogModel(models.data?.models, choice, preferred)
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
        const text = [brief.trim(), ...files.map((f) => f.text)].filter(Boolean).join('\n\n')
        const sent = await run({
            kind: 'AddConfiguredTask',
            id: crypto.randomUUID(),
            start,
            title: (brief.trim() || files[0]?.path || 'Task').split('\n')[0].slice(0, 120),
            untitled: true,
            instructions: text,
            model: models.data ? resolved.model : null,
            reasoning_effort: models.data ? resolved.effort : null,
            billing: 'posthog-gateway',
        })
        if (sent) {
            props.onItem(start ? String(sent.id) : null)
        }
    }
    const running = props.item === 'new-running'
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
                        setFileError(failureMessage(err, 'Could not upload the file. Try again.'))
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
                                <HogAttachmentChip
                                    key={f.path}
                                    file={f}
                                    onRemove={() => setFiles((prev) => prev.filter((item) => item !== f))}
                                />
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
                            tooltip="Attach files"
                            disabled={uploading || busy}
                            onClick={() => picker.current?.click()}
                        >
                            <IconPlus />
                        </Button>
                        <HogModelChoice
                            models={models.data?.models}
                            error={models.error}
                            onRetry={models.reload}
                            value={choice}
                            preferred={preferred}
                            onChange={setChoice}
                        />
                    </>
                }
            />
            <footer>
                {(error || fileError) && <p role="alert">{error || fileError}</p>}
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
const TASK_NOT_STARTED = 'This run has not started yet. It can take a few minutes. You can stop it and try again.'

type Attempt = Conversation['attempts'][number]

function attemptOrder(a: Attempt, b: Attempt): number {
    return Date.parse(a.started_at) - Date.parse(b.started_at) || a.id.localeCompare(b.id)
}

function TaskAttempt({
    project,
    hog,
    attempt,
    result,
    taskLive,
}: {
    project: number
    hog: string
    attempt: Attempt
    result?: string
    taskLive: boolean
}): JSX.Element {
    const running = taskLive && !attempt.finished_at && RUNNING.has(attempt.status)
    const stream = useRunStream(project, running ? attempt.task_id : undefined, running ? attempt.id : undefined)
    const streamed = stream.work
    const logged = useMemo(() => readRunWork(attempt.logs), [attempt.logs])
    const personText = attempt.followup_text === undefined ? attempt.followup : attempt.followup_text
    const agentText = attempt.followup_text === null ? attempt.followup : undefined
    const followup = personText?.trim() ? splitUserText(sentText(personText)) : undefined
    const loggedMessages = readRunLog(attempt.logs).messages.filter(
        (message) => message.text.trim() && !(message.fromUser && message.text.trim() === personText?.trim())
    )
    const messages: RunMessage[] = loggedMessages.some((message) => !message.fromUser)
        ? loggedMessages
        : [...loggedMessages, ...(attempt.reply?.trim() ? [{ fromUser: false, text: attempt.reply }] : [])]
    const shown = messages.filter((message) => message.fromUser || message.text.trim() !== result?.trim())
    return (
        <div className="HogsTaskTurn">
            {followup?.body && (
                <QuillHumanBubble>
                    <LazyLemonMarkdown disableImages="all" disableMentions>
                        {followup.body}
                    </LazyLemonMarkdown>
                </QuillHumanBubble>
            )}
            {followup?.attachments.length ? (
                <div className="HogsChatAttachments">
                    {followup.attachments.map((path) => (
                        <ChatAttachment key={path} hog={hog} path={path} />
                    ))}
                </div>
            ) : null}
            {agentText?.trim() && (
                <QuillAssistantBubble>
                    <TaskReply text={agentText} />
                </QuillAssistantBubble>
            )}
            <HogTurnWork
                work={running && streamed.items.length ? streamed : logged}
                live={running}
                stopped={attempt.status === 'cancelled'}
                failed={attempt.status === 'failed'}
                startedAt={attempt.started_at}
                finishedAt={attempt.finished_at ?? undefined}
                notStartedText={TASK_NOT_STARTED}
            />
            {shown.map((message, index) =>
                message.fromUser ? (
                    <QuillHumanBubble key={index}>
                        <LazyLemonMarkdown disableImages="all" disableMentions>
                            {message.text.trim()}
                        </LazyLemonMarkdown>
                    </QuillHumanBubble>
                ) : (
                    <QuillAssistantBubble key={index}>
                        <TaskReply text={message.text} />
                    </QuillAssistantBubble>
                )
            )}
        </div>
    )
}

export function HogTaskDetail(props: WorkProps & { task: WorkTask }): JSX.Element {
    const { task } = props
    const state = useWorkState(props.project, props.hog)
    const liveTasks = useLiveTasks(props.project, props.hog)
    const relatives = (state?.tasks ?? []).filter((t) => t.id === task.parent || t.parent === task.id)
    const receipts =
        state?.activity?.filter((e) => e.delivery && typeof e.subject === 'object' && e.subject.Task === task.id) ?? []

    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const [text, setText] = useState('')
    const [draft, setDraft] = useState(task.draft ?? '')
    const [always, setAlways] = useState(false)
    const [failure, setFailure] = useState('')
    const [sending, setSending] = useState(false)
    const [confirmingDelete, setConfirmingDelete] = useState(false)
    const footer = useHogComposerSlot()
    const base = topicUrl(props) + '/tasks/' + encodeURIComponent(task.id)
    const history = useWorkRead<Conversation>(
        base + '/conversation/?revision=' + encodeURIComponent(task.updated_at),
        base
    )
    const runsLoading = !history.data && !history.error
    const taskLive = liveTasks.has(task.id)
    const ran = Boolean(history.data?.attempts.length)
    const canStop = taskLive && !text.trim()
    const review = { task: task.id, expected_review: task.review_version }
    const hold = task.column === 'NeedsYou' && !task.input_question
    const question = task.input_question?.trim()
    const outcome =
        state && task.assignment !== 'Human' && !task.review_before_start ? heldOutcome(state, task) : 'waiting'
    const ended = outcome !== 'waiting'
    const canSendBack = hold && !ended && ran && task.assignment !== 'Human'
    const shownResult = ended ? undefined : task.result
    const failureText = stripMarkdown(task.result ?? '').trim() || 'The run failed before it finished.'
    const earlier =
        ended && state
            ? (groupedReviews(state)
                  .find((g) => g.tasks.some((t) => t.id === task.id))
                  ?.tasks.filter((t) => t.id !== task.id) ?? [])
            : []
    const { catalogue } = useValues(modelCatalogueLogic)
    const modelName = task.model
        ? (catalogue.find((option) => option.model === task.model)?.display_name ?? task.model)
        : 'Default model'
    const request = splitUserText(sentText(task.instructions || task.title))
    const outputFiles = (task.files ?? []).filter((file) => !request.attachments.includes(file))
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
            setFailure(failureMessage(err, 'Could not send your message to this task. Try again.'))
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
                    canStop ? (
                        <Button
                            variant="secondary"
                            size="icon"
                            aria-label="Stop task"
                            tooltip="Stop task"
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
                        <span className="HogsTaskModel">{modelName}</span>
                        {canSendBack && (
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
            : outcome === 'failed'
              ? failureText
              : outcome === 'stopped'
                ? 'You stopped this run before it finished.'
                : task.assignment === 'Human'
                  ? 'This step is yours. Mark it done when you finish.'
                  : state && movedByPerson(state, task)
                    ? 'You moved this task here.'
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
            : ended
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
                        tooltip="Delete task"
                        disabled={busy}
                        onClick={() => setConfirmingDelete(true)}
                    >
                        <IconTrash />
                    </Button>,
                    header
                )}
            <AlertDialog open={confirmingDelete} onOpenChange={setConfirmingDelete}>
                <AlertDialogContent>
                    <AlertDialogHeader>
                        <AlertDialogTitle>Delete this task?</AlertDialogTitle>
                        <AlertDialogDescription>
                            This removes the task and its result from this Hog. You cannot undo this.
                        </AlertDialogDescription>
                    </AlertDialogHeader>
                    <AlertDialogFooter>
                        <AlertDialogClose render={<Button variant="outline" />}>Cancel</AlertDialogClose>
                        <AlertDialogClose
                            render={<Button variant="destructive-outline" />}
                            onClick={async () => {
                                if (await run({ kind: 'DeleteTask', task: task.id })) {
                                    props.onItem(null)
                                }
                            }}
                        >
                            Delete
                        </AlertDialogClose>
                    </AlertDialogFooter>
                </AlertDialogContent>
            </AlertDialog>
            <div className="HogsTaskTurn">
                {request.body && (
                    <QuillHumanBubble>
                        <LazyLemonMarkdown disableImages="all" disableMentions>
                            {request.body}
                        </LazyLemonMarkdown>
                    </QuillHumanBubble>
                )}
                {request.attachments.length > 0 && (
                    <div className="HogsChatAttachments">
                        {request.attachments.map((path) => (
                            <ChatAttachment key={path} hog={props.hog} path={path} />
                        ))}
                    </div>
                )}
                <p className="HogsTaskTurn__meta HogsTaskTurn__meta--end">
                    <HogTime time={task.created_at} />
                </p>
            </div>
            {[...(history.data?.attempts ?? [])].sort(attemptOrder).map((attempt) => (
                <TaskAttempt
                    key={attempt.id}
                    project={props.project}
                    hog={props.hog}
                    attempt={attempt}
                    result={task.result}
                    taskLive={taskLive}
                />
            ))}
            {runsLoading && <HogTranscriptSkeleton label="Loading runs" />}
            {shownResult && (
                <QuillAssistantBubble>
                    <TaskReply text={shownResult} />
                </QuillAssistantBubble>
            )}
            {(relatives.length > 0 || outputFiles.length > 0) && (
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
                    {outputFiles.map((file) => (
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
                                <small>Adds a rule for every action of this kind in this Hog, not only this one.</small>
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
            {history.error && (
                <Callout tone="destructive" role="alert">
                    <CalloutIcon />
                    <CalloutContent>
                        <CalloutDescription>Could not load the runs for this task.</CalloutDescription>
                    </CalloutContent>
                    <CalloutActions>
                        <Button size="sm" variant="outline" onClick={history.reload}>
                            Retry
                        </Button>
                    </CalloutActions>
                </Callout>
            )}
            {(error || failure) && <p role="alert">{error || failure}</p>}
        </section>
    )
}
