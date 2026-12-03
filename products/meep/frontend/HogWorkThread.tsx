import './hogWork.scss'
import './hogReports.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import { IconArchive, IconChevronDown, IconEllipsis, IconExternal } from '@posthog/icons'
import {
    Button,
    Collapsible,
    CollapsibleTrigger,
    CollapsibleContent,
    DropdownMenu,
    DropdownMenuTrigger,
    DropdownMenuContent,
    DropdownMenuItem,
} from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'

import { QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'

import { hogUrl } from './hogSections'
import { HogTime } from './HogTime'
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
    Resolved: ['Fixed', 'Fixed elsewhere', 'No action needed'],
    Dismissed: ['Already fixed', 'Report unclear', 'Analysis wrong', 'Won’t fix: intentional', 'Not relevant'],
}
export function HogThreadDetail(props: WorkProps & { thread: WorkThread }): JSX.Element {
    const { thread } = props
    const { run, busy, error } = useHogCommand(props.project, props.hog)
    const [decision, setDecision] = useState<keyof typeof reasons>()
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
        <article className="MeepWorkDetail MeepReportDetail space-y-3">
            <header className="MeepReportDetail__head">
                <h2>{thread.subject}</h2>
                <DropdownMenu>
                    <DropdownMenuTrigger render={<Button size="icon-sm" aria-label="Report actions" />}>
                        <IconEllipsis />
                    </DropdownMenuTrigger>
                    <DropdownMenuContent align="end">
                        {thread.unseen && (
                            <DropdownMenuItem
                                disabled={busy}
                                onClick={() => void run({ kind: 'MarkSeen', thread: thread.id })}
                            >
                                Mark as read
                            </DropdownMenuItem>
                        )}
                        <DropdownMenuItem
                            disabled={busy}
                            onClick={async () => {
                                if (await run({ kind: 'ArchiveThread', thread: thread.id })) {
                                    props.onItem(null)
                                }
                            }}
                        >
                            <IconArchive />
                            Archive thread
                        </DropdownMenuItem>
                    </DropdownMenuContent>
                </DropdownMenu>
            </header>
            <p className="MeepReportDetail__meta">
                {thread.unseen && <span className="MeepUnread" aria-label="Unread" />}
                <span>{report ? 'Scout report' : 'Report'}</span>
                {thread.updated_at && (
                    <>
                        <span aria-hidden>·</span>
                        <HogTime time={thread.updated_at} />
                    </>
                )}
            </p>
            {(report?.external?.url || (report && ordered.length > 1)) && (
                <div className="MeepReportDetail__controls">
                    {report && ordered.length > 1 && index >= 0 && (
                        <>
                            <Button
                                variant="outline"
                                size="sm"
                                disabled={index === 0}
                                onClick={() => props.onItem(ordered[index - 1].id)}
                            >
                                Previous report
                            </Button>
                            <Button
                                variant="outline"
                                size="sm"
                                disabled={index === ordered.length - 1}
                                onClick={() => props.onItem(ordered[index + 1].id)}
                            >
                                Next report
                            </Button>
                        </>
                    )}
                    {report?.external?.url && (
                        <Button
                            variant="outline"
                            size="sm"
                            nativeButton={false}
                            render={<LinkPrimitive to={report.external.url} target="_blank" />}
                        >
                            <IconExternal />
                            Open in PostHog
                        </Button>
                    )}
                </div>
            )}
            {report?.priority && <small>{report.priority}</small>}
            <QuillAssistantMarkdown id={thread.id} content={thread.summary} />
            {report?.impact && (
                <section>
                    <h4>Impact</h4>
                    <QuillAssistantMarkdown id={thread.id + '-impact'} content={report.impact} />
                </section>
            )}
            {report?.proposal && (
                <section>
                    <h4>Proposal</h4>
                    <QuillAssistantMarkdown id={thread.id + '-proposal'} content={report.proposal} />
                </section>
            )}
            {report?.evidence?.map((e, i) => (
                <div key={i} className="border-l pl-3">
                    <QuillAssistantMarkdown id={thread.id + '-evidence-' + i} content={e.description} />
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
                                variant="outline"
                                size="sm"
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
                                variant="outline"
                                size="sm"
                                disabled={busy || !!queued || !!running}
                                onClick={() =>
                                    void chat(
                                        `Investigate the report “${thread.subject}”: confirm the problem and publish its root cause with evidence. Leave the implementation unchanged.`
                                    )
                                }
                            >
                                Investigate
                            </Button>
                            <Button variant="outline" size="sm" onClick={() => setDecision('Resolved')}>
                                Resolve
                            </Button>
                            <Button variant="outline" size="sm" onClick={() => setDecision('Dismissed')}>
                                Dismiss
                            </Button>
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
                </>
            )}
            {thread.messages.length > 0 && (
                <Collapsible className="MeepReportDetail__messages">
                    <CollapsibleTrigger render={<Button size="sm" variant="outline" />}>
                        <IconChevronDown />
                        Messages <small>{thread.messages.length}</small>
                    </CollapsibleTrigger>
                    <CollapsibleContent>
                        {thread.messages.map((m) => (
                            <section key={m.id}>
                                <strong>{m.author}</strong>
                                <QuillAssistantMarkdown id={m.id} content={m.text} />
                            </section>
                        ))}
                    </CollapsibleContent>
                </Collapsible>
            )}
            {error && <p role="alert">{error}</p>}
        </article>
    )
}
