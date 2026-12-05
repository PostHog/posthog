import './hogWork.scss'
import './hogReports.scss'

import { useActions, useAsyncActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useState } from 'react'

import { IconArchive, IconEllipsis, IconExternal } from '@posthog/icons'
import { Button, DropdownMenu, DropdownMenuTrigger, DropdownMenuContent, DropdownMenuItem } from '@posthog/quill'

import { Link, LinkPrimitive } from 'lib/lemon-ui/Link'

import { QuillAssistantMarkdown } from 'products/posthog_ai/frontend/api/primitives'

import type { HogChatCommandApi, HogPendingQuestionApiSuggestionsItem, HogThreadApi } from './generated/api.schemas'
import { hogCommandLogic } from './hogCommandLogic'
import { HogDecisionOption } from './HogDecisionOption'
import { hogLogic } from './hogLogic'
import { type HogSectionProps, hogUrl } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { HogTime } from './HogTime'
import { reportThreads, variantName } from './hogWorkState'

type Suggestion = HogPendingQuestionApiSuggestionsItem
type FactChoice = NonNullable<Exclude<Suggestion, string>['ResolveFacts']>
type Option = { label: string; hint?: string }

const plainOptions: Record<string, Option> = {
    Investigate: { label: 'Investigate', hint: 'The Hog looks into it and reports back.' },
    AnswerInChat: { label: 'Answer in chat', hint: 'Continue in the Hog chat.' },
    Leave: { label: 'Leave it', hint: 'Close this without any action.' },
}

function factOption(choice: FactChoice, fact: (id?: string) => string | undefined): Option {
    switch (choice.resolution) {
        case 'KeepChanged':
            return { label: 'Keep the new fact', hint: fact(choice.changed) }
        case 'KeepExisting':
            return { label: 'Keep the older fact', hint: fact(choice.other) }
        case 'KeepBoth':
            return { label: 'Keep both', hint: 'Both facts stay true.' }
        case 'KeepDependent':
            return { label: 'Keep the older fact', hint: fact(choice.other) }
        case 'RetireDependent':
            return { label: 'Retire the older fact', hint: fact(choice.other) }
        default:
            return { label: 'Resolve facts' }
    }
}

function suggestionOption(suggestion: Suggestion, fact: (id?: string) => string | undefined): Option {
    if (typeof suggestion === 'string') {
        return plainOptions[suggestion] ?? { label: suggestion }
    }
    const { ChooseFileRevision: revision, ResolveFacts: facts, LinkRepository: link } = suggestion
    const { MakeTask: task, AcceptEvidence: evidence, DraftReply: draft, SortAgain: sort } = suggestion
    if (revision) {
        return revision.use_candidate
            ? { label: 'Use the offline edit', hint: `Revision ${revision.candidate} replaces the current file.` }
            : { label: 'Keep the current file', hint: `Revision ${revision.current} stays.` }
    }
    if (facts) {
        return factOption(facts, fact)
    }
    if (link) {
        return { label: `Link ${link.repository}`, hint: 'The Hog can read this code and open pull requests.' }
    }
    if (task) {
        return { label: 'Create a task', hint: task.title }
    }
    if (evidence) {
        return evidence.fact
            ? { label: 'Save as a fact', hint: evidence.fact }
            : { label: 'Attach to the task', hint: 'The message becomes evidence for the task.' }
    }
    if (draft) {
        return { label: 'Use this reply', hint: draft.task_title }
    }
    if (sort) {
        return { label: 'Sort again', hint: 'The Hog files the message again.' }
    }
    return { label: variantName(suggestion) }
}
const reasons = {
    Resolved: ['Fixed', 'Fixed elsewhere', 'No action needed'],
    Dismissed: ['Already fixed', 'Report unclear', 'Analysis wrong', 'Won’t fix: intentional', 'Not relevant'],
}
export function HogThreadDetail(props: HogSectionProps & { thread: HogThreadApi }): JSX.Element {
    const { thread } = props
    const commandLogic = hogCommandLogic({ project: props.project, hog: props.hog, intent: 'thread' })
    const { busy, error } = useValues(commandLogic)
    const { runCommand: run } = useAsyncActions(commandLogic)
    const [decision, setDecision] = useState<keyof typeof reasons>()
    const { state, replying } = useValues(hogLogic({ project: props.project, hog: props.hog }))
    const logic = hogsLogic({ project: props.project })
    const { queuedChats } = useValues(logic)
    const { setQueuedChat } = useActions(logic)
    const queued = queuedChats[props.hog]
    const ordered = state ? reportThreads(state) : []
    const index = ordered.findIndex((t) => t.id === thread.id)
    const linked =
        state?.tasks.filter(
            (t) =>
                t.from_thread === thread.id ||
                thread.parent_task === t.id ||
                thread.outcomes.some((o) => typeof o === 'object' && o.Task === t.id)
        ) ?? []
    const running = linked.find(
        (t) => t.from_thread === thread.id && (t.column === 'InProgress' || t.column === 'NeedsYou')
    )
    const report = thread.report_sources
    const question = typeof thread.state === 'object' ? thread.state.NeedsYou : undefined
    const sources = thread.messages.filter(
        (m) => m.text.trim() && m.text.trim() !== thread.summary.trim() && m.text.trim() !== question?.reason?.trim()
    )
    const draftReply = question?.suggestions
        .flatMap((suggestion) =>
            typeof suggestion === 'object' && suggestion.DraftReply ? [suggestion.DraftReply.draft] : []
        )
        .find((draft) => !!draft)
    const facts = state?.topic.facts ?? []
    const factText = (id?: string): string | undefined => facts.find((f) => f.id === id)?.text
    const externalUrl = report?.external?.url
    const paging = !!report && ordered.length > 1
    const showPaging = paging && index >= 0
    const showControls = !!externalUrl || paging
    const showSummary = thread.summary.trim() !== question?.reason?.trim()
    const reasonChoice = report?.verdict ? undefined : decision
    const chat = async (text: string): Promise<void> => {
        const command: HogChatCommandApi = {
            kind: 'Chat',
            message_id: crypto.randomUUID(),
            task_id: crypto.randomUUID(),
            text: `${text}\n\nReport ${thread.id}`,
        }
        if (replying) {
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
        <article className="HogsWorkDetail HogsReportDetail space-y-3">
            <header className="HogsReportDetail__head">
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
            <p className="HogsReportDetail__meta">
                {thread.unseen && <span className="HogsUnread" aria-label="Unread" />}
                <span>{report ? 'Scout report' : question ? 'Decision' : 'Report'}</span>
                {thread.updated_at && (
                    <>
                        <span aria-hidden>·</span>
                        <HogTime time={thread.updated_at} />
                    </>
                )}
            </p>
            {showControls && (
                <div className="HogsReportDetail__controls">
                    {showPaging && (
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
                    {externalUrl && (
                        <Button
                            variant="outline"
                            size="sm"
                            nativeButton={false}
                            render={<LinkPrimitive to={externalUrl} target="_blank" />}
                        >
                            <IconExternal />
                            Open in PostHog
                        </Button>
                    )}
                </div>
            )}
            {report?.priority && <small>{report.priority}</small>}
            {showSummary && <QuillAssistantMarkdown id={thread.id} content={thread.summary} />}
            {sources.length > 0 && (
                <section className="HogsThreadSources">
                    <h4>{sources.length === 1 ? 'The message behind this' : 'The messages behind this'}</h4>
                    {sources.map((m) => (
                        <figure key={m.id} className="HogsThreadSource">
                            <figcaption>
                                <strong>{m.author}</strong>
                                {m.at && (
                                    <>
                                        <span aria-hidden>·</span>
                                        <HogTime time={m.at} />
                                    </>
                                )}
                            </figcaption>
                            <QuillAssistantMarkdown id={m.id} content={m.text} />
                        </figure>
                    ))}
                </section>
            )}
            {report?.references.map((r, i) => (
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
            {question && (
                <section className="HogsDecision" aria-label="Your call">
                    <span className="HogsDecision__eyebrow">Your call</span>
                    <p className="HogsDecision__question">{question.reason}</p>
                    {draftReply && <blockquote className="HogsDecision__quote">{draftReply}</blockquote>}
                    <div className="HogsDecision__options">
                        {question.suggestions.map((suggestion, i) => {
                            const option = suggestionOption(suggestion, factText)
                            return (
                                <HogDecisionOption
                                    key={i}
                                    label={option.label}
                                    hint={option.hint}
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
                                />
                            )
                        })}
                    </div>
                </section>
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
                    {reasonChoice && (
                        <fieldset>
                            <legend>{reasonChoice === 'Resolved' ? 'How was it resolved?' : 'Why dismiss it?'}</legend>
                            {reasons[reasonChoice].map((reason) => (
                                <Button
                                    key={reason}
                                    disabled={busy}
                                    onClick={async () => {
                                        if (
                                            await run({
                                                kind: 'SetReportVerdict',
                                                thread: thread.id,
                                                outcome: reasonChoice,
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
            {error && <p role="alert">{error}</p>}
        </article>
    )
}
