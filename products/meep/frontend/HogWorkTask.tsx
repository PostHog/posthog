import './hogWork.scss'

import { router } from 'kea-router'
import Papa from 'papaparse'
import { useLayoutEffect, useState } from 'react'
import { createPortal } from 'react-dom'

import { IconChevronRight, IconEllipsis, IconClock } from '@posthog/icons'
import {
    Button,
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
    DropdownMenu,
    DropdownMenuContent,
    DropdownMenuItem,
    DropdownMenuTrigger,
} from '@posthog/quill'

import api from 'lib/api'
import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'
import { Link } from 'lib/lemon-ui/Link'

import { ChatAttachment, uploadChatFile } from './chatFiles'
import { HogComposerFrame } from './HogChatComposer'
import { hogUrl } from './hogSections'
import { WorkProps, WorkTask, columns, useWorkRead, useWorkState, variantName } from './hogWorkState'
import { replicaUrl } from './replica'
import { useHogCommand } from './useHogCommand'

interface Models {
    models: { id: string; name: string; supported_efforts: string[] }[]
    selected?: string
}
interface Conversation {
    attempts: { id: string; started_at: string; status: string; logs: string; reply?: string; followup?: string }[]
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
    return (
        <section className="space-y-3">
            <h3>New task</h3>
            <label className="block">
                Task brief
                <textarea
                    className="block w-full rounded border p-2"
                    value={brief}
                    onChange={(e) => setBrief(e.target.value)}
                    rows={5}
                />
            </label>
            <div className="flex flex-wrap gap-3">
                <label>
                    Model{' '}
                    <select
                        value={selected}
                        onChange={(e) => {
                            setModel(e.target.value)
                            setEffort('')
                        }}
                    >
                        <option value="">Default</option>
                        {models?.models.map((m) => (
                            <option key={m.id} value={m.id}>
                                {m.name}
                            </option>
                        ))}
                    </select>
                </label>
                <label>
                    Reasoning effort{' '}
                    <select value={effort} onChange={(e) => setEffort(e.target.value)}>
                        <option value="">Default</option>
                        {models?.models
                            .find((m) => m.id === selected)
                            ?.supported_efforts?.map((e) => (
                                <option key={e}>{e}</option>
                            ))}
                    </select>
                </label>
            </div>
            <label>
                Attach files{' '}
                <input
                    type="file"
                    multiple
                    disabled={uploading || busy}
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
            </label>
            {files.map((f) => (
                <Button key={f.path} onClick={() => setFiles((prev) => prev.filter((item) => item !== f))}>
                    {f.path} ×
                </Button>
            ))}
            <div className="flex gap-2">
                <Button disabled={busy} onClick={() => props.onItem(null)}>
                    Cancel
                </Button>
                <Button
                    variant={props.item === 'new-running' ? 'default' : 'primary'}
                    disabled={disabled}
                    onClick={() => void submit(false)}
                >
                    Queue
                </Button>
                <Button
                    variant={props.item === 'new-running' ? 'primary' : 'default'}
                    disabled={disabled}
                    onClick={() => void submit(true)}
                >
                    Start
                </Button>
            </div>
            {(error || fileError || modelError) && <p role="alert">{error || fileError || modelError}</p>}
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

interface TaskStep {
    title: string
    status?: string
    input?: unknown
    output?: unknown
}
function TaskAttempt({ attempt, result }: { attempt: Conversation['attempts'][number]; result?: string }): JSX.Element {
    const messages: string[] = []
    const steps = new Map<string, TaskStep>()
    for (const line of attempt.logs.split('\n')) {
        if (!line) {
            continue
        }
        try {
            const { notification } = JSON.parse(line)
            const update = notification?.params?.update
            if (update?.sessionUpdate === 'agent_message_chunk' && typeof update.content?.text === 'string') {
                messages.push(update.content.text)
            } else if (
                notification?.method === '_posthog/user_message' &&
                typeof notification.params?.content === 'string'
            ) {
                messages.push('\n' + notification.params.content + '\n')
            } else if (update?.toolCallId && ['tool_call', 'tool_call_update'].includes(update.sessionUpdate)) {
                const prior = steps.get(update.toolCallId)
                steps.set(update.toolCallId, {
                    title: update.title || prior?.title || 'Tool call',
                    status: update.status ?? prior?.status,
                    input: update.rawInput ?? prior?.input,
                    output: update.rawOutput ?? prior?.output,
                })
            }
        } catch {
            continue
        }
    }
    const reply = messages.join('') || attempt.reply
    return (
        <article className="MeepWorkAttempt">
            <header>
                <strong>{attempt.status}</strong> <small>{new Date(attempt.started_at).toLocaleString()}</small>
            </header>
            {steps.size > 0 && (
                <details>
                    <summary>
                        {steps.size} {steps.size === 1 ? 'step' : 'steps'}
                    </summary>
                    {Array.from(steps, ([key, step]) => (
                        <details key={key} className="MeepWorkStep">
                            <summary>
                                {step.title} <small>{step.status}</small>
                            </summary>
                            {step.input != null && (
                                <pre>
                                    {typeof step.input === 'string' ? step.input : JSON.stringify(step.input, null, 2)}
                                </pre>
                            )}
                            {step.output != null && (
                                <pre>
                                    {typeof step.output === 'string'
                                        ? step.output
                                        : JSON.stringify(step.output, null, 2)}
                                </pre>
                            )}
                        </details>
                    ))}
                </details>
            )}
            {reply?.trim() && reply.trim() !== result?.trim() && <TaskReply text={reply} />}
            {attempt.followup && <TaskReply text={attempt.followup} />}
        </article>
    )
}
export function HogTaskDetail(props: WorkProps & { task: WorkTask }): JSX.Element {
    const { task } = props
    const state = useWorkState(props.project, props.hog)
    const relatives = (state?.tasks ?? []).filter((t) => t.id === task.parent || t.parent === task.id)
    const origin = state?.threads.find((t) => t.id === task.from_thread)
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
        setFooter(document.getElementById('meep-task-composer'))
    }, [])
    const base = topicUrl(props) + '/tasks/' + encodeURIComponent(task.id)
    const history = useWorkRead<Conversation>(base + '/conversation/?revision=' + encodeURIComponent(task.updated_at))
    const review = { task: task.id, expected_review: task.review_version }
    const hold = task.column === 'NeedsYou' && !task.input_question
    const stalled = hold && !task.action && !task.review_before_start && task.assignment !== 'Human' && !!task.result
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
        <div className="MeepSectionComposer MeepChatComposer">
            <HogComposerFrame
                value={text}
                onChange={setText}
                onSubmit={() => void send()}
                busy={sending || busy}
                submitLabel={task.queued && task.column === 'Todo' ? 'Start with message' : 'Send message'}
                placeholder={
                    task.queued && task.column === 'Todo' ? 'Start this task with a message' : 'Message about this task'
                }
                controls={
                    hold &&
                    !stalled &&
                    task.assignment !== 'Human' && (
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
                    )
                }
            />
        </div>
    )
    return (
        <section className="MeepWorkDetail MeepTaskDetail">
            <div className="MeepTaskTrail">
                <Button size="sm" onClick={() => props.onItem(null)}>
                    Back
                </Button>
                {origin && (
                    <Link to={hogUrl(props.hog, origin.report_sources ? 'inbox' : 'chat', origin.id)}>
                        <span>Original request · {origin.subject || origin.messages[0]?.text.split('\n')[0]}</span>
                        <IconChevronRight />
                    </Link>
                )}
                <DropdownMenu>
                    <DropdownMenuTrigger
                        render={<Button size="icon-sm" className="ml-auto" aria-label="Task actions" />}
                    >
                        <IconEllipsis />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        <DropdownMenuItem
                            variant="destructive"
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
                            Delete task
                        </DropdownMenuItem>
                    </DropdownMenuContent>
                </DropdownMenu>
            </div>
            <div className="MeepTaskBrief">
                <LazyLemonMarkdown disableImages="all" disableMentions>
                    {task.instructions || task.title}
                </LazyLemonMarkdown>
            </div>
            {history.data?.attempts.map((attempt) => (
                <TaskAttempt key={attempt.id} attempt={attempt} result={task.result} />
            ))}
            {task.result && (
                <section className="MeepTaskResult">
                    <h4>PostHog agent</h4>
                    <TaskReply text={task.result} />
                </section>
            )}
            {relatives.length > 0 && (
                <section>
                    <h4>Related work</h4>
                    <div className="MeepRelatedGroup">
                        {relatives.map((t) => (
                            <Link
                                key={t.id}
                                className="MeepRelatedRow"
                                to={hogUrl(
                                    props.hog,
                                    t.assignment === 'ChatAnswer' ? 'chat' : 'tasks',
                                    t.assignment === 'ChatAnswer' ? t.from_thread : t.id
                                )}
                            >
                                <span className="MeepWorkMark" data-column={t.column} />
                                <span>
                                    <small>{t.id === task.parent ? 'Parent task' : 'Subtask'}</small>
                                    <strong>{t.title}</strong>
                                </span>
                                <small>{columns[t.column]}</small>
                                <IconChevronRight />
                            </Link>
                        ))}
                    </div>
                </section>
            )}
            {!!task.files?.length && (
                <section>
                    <h4>Files</h4>
                    {task.files.map((file) => (
                        <Link className="block" key={file} to={hogUrl(props.hog, 'files', file)}>
                            {file}
                        </Link>
                    ))}
                </section>
            )}
            {receipts.map((receipt) => (
                <p key={receipt.delivery}>
                    <small>{new Date(receipt.at).toLocaleString()}</small> {receipt.text}
                </p>
            ))}

            {task.input_question && (
                <p>
                    <strong>{task.input_question}</strong>
                </p>
            )}
            {task.action && task.column === 'NeedsYou' && <p>{task.action.label}</p>}
            {task.draft &&
                (hold ? (
                    <label>
                        Draft for your review
                        <textarea
                            value={draft}
                            className="block w-full rounded border p-2"
                            onChange={(e) => setDraft(e.target.value)}
                        />
                    </label>
                ) : (
                    <p>{task.draft}</p>
                ))}
            <div className="flex flex-wrap items-center gap-2">
                {task.column === 'Todo' && task.queued && (
                    <Button disabled={busy} onClick={() => void run({ kind: 'StartTask', task: task.id })}>
                        Start
                    </Button>
                )}
                {task.column === 'InProgress' && (
                    <Button disabled={busy} onClick={() => void run({ kind: 'CancelRun', task: task.id })}>
                        Stop
                    </Button>
                )}
                {hold && (
                    <>
                        {task.action && (
                            <label>
                                <input type="checkbox" checked={always} onChange={(e) => setAlways(e.target.checked)} />{' '}
                                Always allow this action
                            </label>
                        )}
                        <Button
                            disabled={busy}
                            onClick={() =>
                                void run({
                                    kind: 'Approve',
                                    ...review,
                                    edited_draft: task.draft ? draft : null,
                                    always,
                                    rule_id: crypto.randomUUID(),
                                })
                            }
                        >
                            {task.review_before_start
                                ? 'Approve start'
                                : task.action?.label || (stalled ? 'Dismiss' : 'Mark done')}
                        </Button>
                        {(stalled || variantName(task.assignment) === 'Routine') && (
                            <Button disabled={busy} onClick={() => void run({ kind: 'SendBack', ...review, note: '' })}>
                                Try again
                            </Button>
                        )}
                        {task.review_before_start && task.parent && (
                            <Button disabled={busy} onClick={() => void run({ kind: 'DeclineFollowUp', ...review })}>
                                Decline follow-up
                            </Button>
                        )}
                    </>
                )}
            </div>
            {!!task.suggestions?.length && (
                <section>
                    <h4>Suggested next steps</h4>
                    {task.suggestions.map((title) => (
                        <div key={title} className="MeepWorkReview">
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
                </section>
            )}
            {task.log?.length > 0 && (
                <Collapsible variant="folder" className="MeepTaskActivity">
                    <CollapsibleTrigger>
                        <IconClock /> Activity <span>{task.log.length}</span>
                    </CollapsibleTrigger>
                    <CollapsibleContent>
                        <ol>
                            {task.log.map((e, i) => (
                                <li key={i}>
                                    <time dateTime={e.at}>{new Date(e.at).toLocaleString()}</time>
                                    <span>{e.text}</span>
                                </li>
                            ))}
                        </ol>
                    </CollapsibleContent>
                </Collapsible>
            )}
            {footer ? createPortal(composer, footer) : composer}
            {(error || failure || history.error) && <p role="alert">{error || failure || history.error}</p>}
        </section>
    )
}
