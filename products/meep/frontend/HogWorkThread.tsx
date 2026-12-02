import './hogWork.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import { Button } from '@posthog/quill'

import { Link } from 'lib/lemon-ui/Link'

import { hogUrl } from './hogSections'
import { Variant, WorkProps, WorkThread, reportThreads, useWorkState, variantName } from './hogWorkState'
import { meepLogic } from './meepLogic'
import { conversation } from './replica'
import { useHogCommand } from './useHogCommand'

function suggestionLabel(suggestion: Variant): string {
    const name = variantName(suggestion)
    if (typeof suggestion === 'object') {
        const data = suggestion[name] as {
            resolution?: string
            use_candidate?: boolean
            current?: number
            candidate?: number
            repository?: string
            title?: string
            fact?: string
        }
        switch (name) {
            case 'ChooseFileRevision':
                return `Use revision ${data.use_candidate ? data.candidate : data.current}`
            case 'ResolveFacts':
                return (
                    (
                        {
                            KeepChanged: 'Keep A',
                            KeepExisting: 'Keep B',
                            KeepBoth: 'Keep both',
                            KeepDependent: 'Keep B',
                            RetireDependent: 'Retire B',
                        } as Record<string, string>
                    )[data.resolution ?? ''] ?? 'Resolve facts'
                )
            case 'LinkRepository':
                return 'Link ' + data.repository
            case 'MakeTask':
                return 'Create task · ' + data.title
            case 'AcceptEvidence':
                return data.fact ? 'Save fact · ' + data.fact : 'Attach to task'
        }
    }
    return (
        (
            {
                Leave: 'Leave it',
                DraftReply: 'Draft a reply',
                AnswerInChat: 'Answer in chat',
                SortAgain: 'Sort again',
            } as Record<string, string>
        )[name] ?? name
    )
}
const reasons = {
    Resolved: ['Fixed', 'Fixed outside Meep', 'No action needed'],
    Dismissed: ['Already fixed', 'Report unclear', 'Analysis wrong', 'Won’t fix: intentional', 'Not relevant'],
}
export function HogThreadDetail(props: WorkProps & { thread: WorkThread }): JSX.Element {
    const { thread } = props
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const [decision, setDecision] = useState<keyof typeof reasons>()
    const [ask, setAsk] = useState('')
    const state = useWorkState(props.project, props.hog)
    const logic = meepLogic({ project: props.project })
    const { hogs, queuedChats } = useValues(logic)
    const { setQueuedChat } = useActions(logic)
    const snapshot = hogs?.[props.hog]
    const queued = queuedChats[props.hog]
    const ordered = state ? reportThreads(state) : []
    const index = ordered.findIndex((t) => t.id === thread.id)
    const linked =
        state?.tasks?.filter(
            (t) =>
                t.from_thread === thread.id ||
                thread.parent_task === t.id ||
                thread.outcomes?.some((o) => typeof o === 'object' && o.Task === t.id)
        ) ?? []
    const running = linked.find(
        (t) => t.from_thread === thread.id && (t.column === 'InProgress' || t.column === 'NeedsYou')
    )
    const report = thread.report_sources
    const question = typeof thread.state === 'object' && thread.state.NeedsYou
    const chat = async (text: string): Promise<void> => {
        const command = {
            kind: 'Chat',
            message_id: crypto.randomUUID(),
            task_id: crypto.randomUUID(),
            text: `${text}\n\nReport ${thread.id}`,
        }
        if (snapshot && conversation(snapshot).some((m) => m.waiting)) {
            if (!queued) {
                setQueuedChat(props.hog, {
                    status: 'queued',
                    envelope: { id: crypto.randomUUID(), topic: props.hog, command },
                })
                router.actions.push(hogUrl(props.hog))
            }
        } else if (await run(command)) {
            router.actions.push(hogUrl(props.hog))
        }
    }
    return (
        <article className="MeepWorkDetail space-y-3">
            <div className="flex items-center gap-2">
                <Button onClick={() => props.onItem(null)}>Back</Button>
                {report && index >= 0 && (
                    <>
                        <Button disabled={index === 0} onClick={() => props.onItem(ordered[index - 1].id)}>
                            Previous report
                        </Button>
                        <Button
                            disabled={index === ordered.length - 1}
                            onClick={() => props.onItem(ordered[index + 1].id)}
                        >
                            Next report
                        </Button>
                    </>
                )}
                {report?.external?.url && (
                    <Link to={report.external.url} target="_blank">
                        Open in PostHog
                    </Link>
                )}
            </div>
            <h3>{thread.subject}</h3>
            {report?.priority && <small>{report.priority}</small>}
            <p className="whitespace-pre-wrap">{thread.summary}</p>
            {report?.impact && (
                <p>
                    <strong>Impact</strong> {report.impact}
                </p>
            )}
            {report?.proposal && (
                <p>
                    <strong>Proposal</strong> {report.proposal}
                </p>
            )}
            {report?.evidence?.map((e, i) => (
                <div key={i} className="border-l pl-3">
                    <p>{e.description}</p>
                    <small>
                        {e.kind} {e.at && new Date(e.at).toLocaleDateString()}{' '}
                        {/^https?:\/\//i.test(e.source_id) ? (
                            <Link to={e.source_id} target="_blank">
                                {e.source_id}
                            </Link>
                        ) : (
                            e.source_id
                        )}
                    </small>
                </div>
            ))}
            {report?.references?.map((r, i) => (
                <p key={i}>
                    {/^https?:\/\//i.test(r) ? (
                        <Link to={r} target="_blank">
                            {r}
                        </Link>
                    ) : (
                        r
                    )}
                </p>
            ))}
            {!!linked.length && (
                <section>
                    <h4>Linked tasks</h4>
                    {linked.map((t) => (
                        <Link
                            className="block"
                            key={t.id}
                            to={hogUrl(
                                props.hog,
                                t.assignment === 'ChatAnswer' ? 'chat' : 'tasks',
                                t.assignment === 'ChatAnswer' ? null : t.id
                            )}
                        >
                            {t.title}
                        </Link>
                    ))}
                </section>
            )}
            {state?.activity
                ?.filter((a) => a.delivery && typeof a.subject === 'object' && a.subject.Thread === thread.id)
                .map((a) => (
                    <p key={a.delivery}>
                        {a.text} <small>{new Date(a.at).toLocaleString()}</small>
                    </p>
                ))}
            {question && (
                <>
                    <p>{question.reason}</p>
                    <div className="flex flex-wrap gap-2">
                        {question.suggestions.map((suggestion, i) => (
                            <Button
                                key={i}
                                disabled={busy}
                                onClick={async () => {
                                    if (
                                        await run({
                                            kind: 'Answer',
                                            thread: thread.id,
                                            expected_review: thread.review_version,
                                            suggestion,
                                            task_id: crypto.randomUUID(),
                                        })
                                    ) {
                                        props.onItem(null)
                                    }
                                }}
                            >
                                {suggestionLabel(suggestion)}
                            </Button>
                        ))}
                    </div>
                </>
            )}
            {queued && <p role="status">A message is queued for this Hog.</p>}
            {report && (
                <>
                    {report.verdict ? (
                        <div>
                            {report.verdict.outcome} · {report.verdict.reason}{' '}
                            <Button
                                disabled={busy}
                                onClick={() =>
                                    void run({ kind: 'SetReportVerdict', thread: thread.id, outcome: null, reason: '' })
                                }
                            >
                                Reopen
                            </Button>
                        </div>
                    ) : (
                        <div className="flex flex-wrap gap-2">
                            {running && <Link to={hogUrl(props.hog, 'tasks', running.id)}>Open the running task</Link>}
                            <Button
                                disabled={busy || !!queued || !!running}
                                onClick={() =>
                                    void chat(
                                        `Implement the report “${thread.subject}”: confirm the problem, make the proposed change, and explain how you checked it.`
                                    )
                                }
                            >
                                Implement
                            </Button>
                            <Button
                                disabled={busy || !!queued || !!running}
                                onClick={() =>
                                    void chat(
                                        `Investigate the report “${thread.subject}”: confirm the problem and publish its root cause with evidence. Leave the implementation unchanged.`
                                    )
                                }
                            >
                                Investigate
                            </Button>
                            <Button onClick={() => setDecision('Resolved')}>Resolve</Button>
                            <Button onClick={() => setDecision('Dismissed')}>Dismiss</Button>
                        </div>
                    )}
                    {decision && !report.verdict && (
                        <fieldset>
                            <legend>{decision === 'Resolved' ? 'How was it resolved?' : 'Why dismiss it?'}</legend>
                            {reasons[decision].map((reason) => (
                                <Button
                                    key={reason}
                                    disabled={busy}
                                    onClick={async () => {
                                        if (
                                            await run({
                                                kind: 'SetReportVerdict',
                                                thread: thread.id,
                                                outcome: decision,
                                                reason,
                                            })
                                        ) {
                                            setDecision(undefined)
                                        }
                                    }}
                                >
                                    {reason}
                                </Button>
                            ))}
                        </fieldset>
                    )}
                    <form
                        onSubmit={(e) => {
                            e.preventDefault()
                            if (ask.trim()) {
                                void chat(`About the report “${thread.subject}”: ${ask.trim()}`)
                            }
                        }}
                    >
                        <label>
                            Ask about it
                            <input
                                className="mx-2 rounded border p-1"
                                value={ask}
                                onChange={(e) => setAsk(e.target.value)}
                            />
                        </label>
                        <Button type="submit" disabled={!ask.trim() || busy || !!queued}>
                            Ask
                        </Button>
                    </form>
                </>
            )}
            {thread.messages.length > 0 && (
                <details>
                    <summary>Messages</summary>
                    {thread.messages.map((m) => (
                        <p key={m.id} className="whitespace-pre-wrap">
                            <strong>{m.author}</strong>
                            <br />
                            {m.text}
                        </p>
                    ))}
                </details>
            )}
            {thread.unseen && (
                <Button disabled={busy} onClick={() => void run({ kind: 'MarkSeen', thread: thread.id })}>
                    Mark as read
                </Button>
            )}
            <Button
                disabled={busy}
                onClick={async () => {
                    if (await run({ kind: 'ArchiveThread', thread: thread.id })) {
                        props.onItem(null)
                    }
                }}
            >
                Archive thread
            </Button>
            {error && <p role="alert">{error}</p>}
        </article>
    )
}
