import './hogChat.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { type ReactNode, useEffect, useRef, useState } from 'react'

import { IconBell, IconCheck, IconMessage, IconStopFilled } from '@posthog/icons'
import {
    Button,
    Callout,
    CalloutActions,
    CalloutClose,
    CalloutContent,
    CalloutDescription,
    CalloutIcon,
    CalloutTitle,
    ChatMessageFooter,
    ChatMessageScroller,
    ChatMessageScrollerContent,
    ChatMessageScrollerItem,
    ChatMessageScrollerProvider,
    ChatMessageScrollerViewport,
    cn,
} from '@posthog/quill'

import { IconLink } from 'lib/lemon-ui/icons'
import { LazyLemonMarkdown } from 'lib/lemon-ui/LemonMarkdown/LazyLemonMarkdown'
import { LinkPrimitive } from 'lib/lemon-ui/Link'
import { copyToClipboard } from 'lib/utils/copyToClipboard'

import {
    QuillHumanBubble,
    QuillAssistantBubble,
    QuillAssistantMarkdown,
    QUILL_ASSISTANT_PROSE_CLASS,
    QuillCopyButton,
    QuillFooterButton,
} from 'products/posthog_ai/frontend/api/primitives'

import { ChatAttachment } from './ChatAttachment'
import { watchEnd } from './chatEnd'
import { ChatUserText, SNAKE_CODE, splitUserText, useChatMarkdown } from './chatMarkdown'
import { chatReferences, systemReference } from './chatReferences'
import { ChatResources } from './ChatResources'
import type { HogCommandApi, HogGoalProposalApi, HogNeedApi } from './generated/api.schemas'
import { HogAnswerReveal } from './HogAnswerReveal'
import { budgetUsedNotice } from './hogBudget'
import { hogBudgetLogic } from './hogBudgetLogic'
import { HogButtonCard } from './HogButtonCard'
import { HogChatComposer } from './HogChatComposer'
import { chatEvent } from './hogChatEvent'
import { HogChatFinding } from './HogChatFinding'
import { HogChatFollowSent } from './HogChatFollowSent'
import { HogChatLatestButton } from './HogChatLatestButton'
import { HogChatNeed } from './HogChatNeed'
import { HogChatProposal } from './HogChatProposal'
import { HogChatReport } from './HogChatReport'
import { HogChatResult } from './HogChatResult'
import { timeMarks, turnStarts } from './hogChatRhythm'
import { HogChatTasks } from './HogChatTasks'
import { HogChatWorking } from './HogChatWorking'
import { hogCommandLogic } from './hogCommandLogic'
import { hogFilesLogic } from './hogFilesLogic'
import { HogLoadError } from './HogLoadError'
import { hogLogic } from './hogLogic'
import { hogModelsLogic } from './hogModelsLogic'
import { type HogNeedAnswer, needAnswer } from './hogNeedAnswer'
import { closureLabel, needKindLabel } from './hogNeedKind'
import { type HogDockNotice, type HogDockRequest, HogNeedsDock } from './HogNeedsDock'
import { HogNeedWaiting } from './HogNeedWaiting'
import { HogPortrait } from './HogPortrait'
import { HogReplyWork } from './HogReplyWork'
import { hogUrl, sectionItems } from './hogSections'
import { hogsLogic } from './hogsLogic'
import { HogTime } from './HogTime'
import { HogTranscriptSkeleton } from './HogTranscriptSkeleton'
import { useVisitMarker } from './hogVisit'
import { needTitle } from './hogWorkState'
import type { ConversationMessage } from './replica'
import { useChatArrivals } from './useChatArrivals'
import { useChatEndAnchor } from './useChatEndAnchor'

const hasSteps = (message: ConversationMessage): boolean =>
    Boolean(message.replyThread) && !message.system && !message.background && message.steps !== 0

const takesChanges = (row: ChatRow | undefined, message: ConversationMessage): row is ChatRow =>
    !!row && !row.changes && !row.messages[0].fromUser && !!message.thread && row.messages[0].thread === message.thread

interface ChatRow {
    id: string
    messages: ConversationMessage[]
    changes: boolean
}

const waitingThreadOf = (messages: ConversationMessage[]): string | undefined =>
    messages.filter((message) => message.waiting).at(-1)?.thread

const TAP_IGNORE = 'a, button, input, textarea, select, [role="button"], [contenteditable="true"]'

function copyChatLink(item: string, label: string): void {
    const url = new URL(window.location.href)
    url.search = new URLSearchParams({ item }).toString()
    url.hash = ''
    void copyToClipboard(url.href, label)
}

export function HogConversation({ project, hog }: { project: number; hog: string }): JSX.Element {
    const { searchParams } = useValues(router)
    const draft = typeof searchParams.draft === 'string' ? searchParams.draft : ''
    const logic = hogsLogic({ project })
    const { error } = useValues(logic)
    const { refresh } = useActions(logic)
    const { loaded, snapshot, messages, liveTasks } = useValues(hogLogic({ project, hog }))
    const { budget, reached: budgetUsed } = useValues(hogBudgetLogic({ project, hog }))
    const { models } = useValues(hogModelsLogic({ project, hog }))
    const commandLogic = hogCommandLogic({ project, hog, intent: 'conversation' })
    const { busy: commandBusy, error: commandError, closedAnswer } = useValues(commandLogic)
    const { runCommand, dismissClosedAnswer } = useActions(commandLogic)
    const filesLogic = hogFilesLogic({ project, hog })
    const { entries: files } = useValues(filesLogic)
    const { requestHogFiles } = useActions(filesLogic)
    const [hideBriefing, setHideBriefing] = useState(false)
    const [latestDistance] = useState(() => Math.max(160, Math.round(window.innerHeight / 4)))
    const [answering, setAnswering] = useState<string>()
    const [replyTarget, setReplyTarget] = useState<string>()
    const [untyped, setUntyped] = useState<string>()
    const [tapped, setTapped] = useState<string>()
    const target = typeof searchParams.item === 'string' ? searchParams.item : undefined
    const hasFileLink = messages.some((message) =>
        message.fromUser ? message.text.includes('File · ') : message.text.includes('](')
    )
    useEffect(() => {
        if (hasFileLink) {
            requestHogFiles()
        }
    }, [hasFileLink, requestHogFiles])
    const markdown = useChatMarkdown(hog, files)
    const lastId = messages.at(-1)?.id
    const events = new Map(
        snapshot ? messages.map((message) => [message.id, chatEvent(snapshot.state, message)] as const) : []
    )
    const rows: ChatRow[] = []
    const receipts = new Map<string, string>()
    for (const message of messages) {
        if (message.needReceipt && message.thread) {
            receipts.set(message.thread, message.text)
            continue
        }
        const changes = Boolean(message.system && !message.need && !events.get(message.id))
        const previous = rows.at(-1)
        if (changes && (previous?.changes || takesChanges(previous, message))) {
            previous!.messages.push(message)
        } else {
            rows.push({ id: message.id, messages: [message], changes })
        }
    }
    const targetRow = target ? rows.find((row) => row.messages.some((message) => message.id === target))?.id : undefined
    const arrivals = useChatArrivals(hog, loaded ? messages.map((message) => message.id) : null)
    const sent = messages.findLast((message) => message.fromUser && arrivals.has(message.id))?.id
    const chat = useRef<HTMLElement>(null)
    const startAtEnd = useRef(true)
    const ready = loaded && !!snapshot
    const visitMarker = useVisitMarker(project, hog, ready ? snapshot : undefined, ready ? lastId : undefined)
    const newRow = visitMarker
        ? rows.find((row) =>
              row.messages.some(
                  (message) => message.id === visitMarker.item_id && (message.thread ?? null) === visitMarker.thread_id
              )
          )?.id
        : undefined
    useEffect(() => {
        const viewport = chat.current?.querySelector<HTMLElement>('.HogsChat__transcript')
        return viewport ? watchEnd(viewport, startAtEnd.current) : undefined
    }, [hog, ready])
    const anchorEnd = useChatEndAnchor()
    const shownNew = useRef<string>()
    useEffect(() => {
        if (target || !newRow || shownNew.current === hog) {
            return
        }
        const row = document.getElementById(newRow)
        if (row && chat.current?.contains(row)) {
            shownNew.current = hog
            row.scrollIntoView({ block: 'start' })
        }
    }, [hog, lastId, target, newRow])
    const lastTarget = useRef<string>()
    useEffect(() => {
        if (target && target !== lastTarget.current) {
            const row = targetRow && document.getElementById(targetRow)
            if (row && chat.current?.contains(row)) {
                lastTarget.current = target
                row.scrollIntoView({ block: 'center' })
                row.focus({ preventScroll: true })
                return
            }
        }
        if (!target) {
            lastTarget.current = undefined
        }
    }, [hog, lastId, target, targetRow])
    if (!loaded) {
        return error ? <HogLoadError project={project} /> : <HogTranscriptSkeleton label="Loading conversation" />
    }
    if (!snapshot) {
        return <p>This Hog is unavailable in this project.</p>
    }
    const session = snapshot.state.tasks.filter((task) => task.assignment === 'ChatAnswer').at(-1)
    const references = chatReferences(snapshot, messages)
    const userParts = new Map(
        messages.filter((message) => message.fromUser).map((message) => [message.id, splitUserText(message.text)])
    )
    const questions = rows.flatMap((row) => {
        const { need, thread } = row.messages[0]
        return need?.status === 'open' && thread ? [{ message: row.id, thread, need }] : []
    })
    const replyNeed = questions.find((question) => question.need.id === replyTarget)?.need
    const openRequests = snapshot.state.open_requests
    const historyNeed = (id: string): HogNeedApi | undefined =>
        snapshot.state.threads.find((thread) => thread.need?.id === id)?.need
    const waitingThread = waitingThreadOf(messages)
    const answeredKnown = !!answering && !!historyNeed(answering)
    const answeredStillOpen = openRequests.some((request) => request.id === answering)
    const workRunning = !!waitingThread || liveTasks.size > 0
    const workingAfterAnswer = answeredKnown && !answeredStillOpen && workRunning
    const dockFirst = workingAfterAnswer ? undefined : openRequests[0]?.id
    const typedNeed = questions.find(
        ({ need }) =>
            need.id === dockFirst && need.id !== untyped && need.options.some((option) => option.input === 'text')
    )?.need
    const composerNeed = replyNeed ?? typedNeed
    const answers = new Map<string, HogNeedAnswer>()
    const answerStatus = new Map<string, string>()
    const shown = new Set(messages.map((message) => message.id))
    for (const { need } of messages) {
        const answer = snapshot && need && needAnswer(snapshot.state, need, shown)
        if (answer) {
            answers.set(need.id, answer)
            if (answer.message) {
                answerStatus.set(answer.message, need.resolution?.message ?? 'Answered.')
            }
        }
    }
    const resultMessages = new Map(
        rows.flatMap((row) => {
            const event = events.get(row.id)
            return event?.kind === 'result' && event.task ? [[event.task.id, row.id] as const] : []
        })
    )
    const goalOf = (row: ChatRow | undefined): string | undefined => {
        const event = row && events.get(row.id)
        if (event?.kind === 'finding') {
            return event.finding.goal_id
        }
        const proposalId = event?.kind === 'result' ? event.task?.proposal_id : undefined
        return proposalId ? (snapshot.state.goal_proposals?.[proposalId]?.goal_id ?? undefined) : undefined
    }
    const rhythm = rows.map((row) => ({
        fromUser: row.messages[0].fromUser,
        first: row.messages[0].at,
        last: row.messages.at(-1)!.at,
    }))
    const timed = timeMarks(rhythm)
    const turns = turnStarts(rhythm, timed)
    const proposalRow = (proposalId: string): string | undefined =>
        rows.find((row) => {
            const event = events.get(row.id)
            const shownOnFinding = event?.kind === 'finding' && event.proposal?.id === proposalId
            return shownOnFinding || row.messages[0].proposal === proposalId
        })?.id
    const measuredLink = (proposal: HogGoalProposalApi): string | undefined => {
        const row = proposalRow(proposal.id)
        if (row) {
            return hogUrl(hog, 'chat', row)
        }
        return proposal.task_id ? hogUrl(hog, 'tasks', proposal.task_id) : undefined
    }
    const latestArrivals = rows.flatMap((row) =>
        !row.messages[0].fromUser && row.messages.some((entry) => arrivals.has(entry.id)) ? [row.id] : []
    )
    const questionThreads = new Set(questions.map((question) => question.thread))
    const needs = sectionItems(snapshot.state, 'needs').filter(
        (item) => item.id !== session?.id && !questionThreads.has(item.id)
    )
    const weekStart = budget?.week_start ?? ''
    const budgetNotice = budget
        ? (messages.findLast(
              (message) =>
                  message.system &&
                  message.text.startsWith('The weekly budget is used.') &&
                  (message.at ?? '') >= weekStart
          )?.text ?? budgetUsedNotice(budget.resets_at))
        : ''
    const showBriefing = needs.length > 0 && !hideBriefing
    const answerNeed = (value: HogCommandApi): void => {
        setAnswering(value.kind === 'ResolveNeed' ? value.need_id : undefined)
        runCommand(value)
    }
    const command: typeof runCommand = (value) => {
        setAnswering(undefined)
        return runCommand(value)
    }
    const answerError = questions.some((question) => question.need.id === answering) ? commandError : null
    const modelChoices = models?.models ?? []
    const taskContext = { hog, state: snapshot.state, live: liveTasks }
    const needContext = { ...taskContext, models: modelChoices, busy: commandBusy, onCommand: answerNeed }
    const proposalCard = (
        proposal: HogGoalProposalApi,
        need?: HogNeedApi,
        bare?: boolean,
        aside?: ReactNode
    ): JSX.Element => (
        <HogChatProposal
            {...needContext}
            proposal={proposal}
            need={need}
            error={answerError}
            resultMessage={proposal.task_id ? resultMessages.get(proposal.task_id) : undefined}
            replying={false}
            bare={bare}
            aside={aside}
            onReply={() => undefined}
        />
    )
    const proposalOf = (row: ChatRow | undefined): HogGoalProposalApi | undefined => {
        const message = row?.messages[0]
        const event = message && events.get(message.id)
        if (event?.kind === 'finding') {
            return event.proposal ?? undefined
        }
        return !event && message?.proposal ? snapshot.state.goal_proposals?.[message.proposal] : undefined
    }
    const requestTitle = (row: ChatRow | undefined, need: HogNeedApi): string =>
        needTitle(snapshot.state, need, proposalOf(row)?.step)
    const rowOfThread = (thread: string): ChatRow | undefined =>
        rows.find((row) => row.id === thread || row.messages[0].thread === thread)
    const historyRow = (id: string): ChatRow | undefined => rows.find((row) => row.messages[0].need?.id === id)
    const laterButton = (id: string): ReactNode =>
        openRequests.length > 1 ? (
            <Button
                size="xs"
                variant="link-muted"
                data-attr="hogs-dock-later"
                onClick={() => command({ kind: 'DeferNeed', need_id: id })}
            >
                Later
            </Button>
        ) : undefined
    const requestCard = (row: ChatRow | undefined, need: HogNeedApi, aside: ReactNode): ReactNode => {
        const proposal = proposalOf(row)
        if (proposal) {
            return proposalCard(proposal, need, false, aside)
        }
        return (
            <HogChatNeed
                {...needContext}
                need={need}
                error={answering === need.id ? answerError : null}
                replying={replyNeed?.id === need.id}
                typed={!replyNeed && typedNeed?.id === need.id}
                aside={aside}
                onReply={() => setReplyTarget(need.id)}
            />
        )
    }
    const dockRequests: HogDockRequest[] = openRequests.map((request) => {
        const row = rowOfThread(request.message_id)
        return {
            id: request.id,
            row: row?.id,
            kind: needKindLabel(request),
            openedAt: request.opened_at,
            card: requestCard(row, request, laterButton(request.id)),
        }
    })
    const noticeFor = (id: string): HogDockNotice | undefined => {
        const need = id === answering ? undefined : historyNeed(id)
        return need?.closure
            ? {
                  status: closureLabel(need.closure) ?? 'Answered',
                  title: requestTitle(historyRow(id), need),
                  reason: need.closure.reason,
              }
            : undefined
    }
    const closedNeed = closedAnswer ? historyNeed(closedAnswer.needId) : undefined
    const closedCard =
        closedAnswer && closedNeed
            ? {
                  id: closedAnswer.needId,
                  kind: needKindLabel(closedNeed),
                  title: requestTitle(historyRow(closedAnswer.needId), closedNeed),
                  status: closureLabel(closedAnswer.closure) ?? 'Answered',
                  reason: closedAnswer.closure.reason.replace(/\.$/, ''),
              }
            : undefined
    const linkedTarget = targetRow
    const missingTarget = !!target && !linkedTarget
    startAtEnd.current = !linkedTarget && !newRow
    const clearTarget = (): void => {
        router.actions.replace(
            router.values.location.pathname,
            Object.fromEntries(Object.entries(searchParams).filter(([key]) => key !== 'item'))
        )
    }
    const waiting = Boolean(waitingThread)
    const researching =
        !!snapshot.live?.scouts?.length ||
        snapshot.state.pending_goal_research.some((trigger) => trigger.status === 'submitted')
    const stopped = [
        waiting && 'the reply',
        liveTasks.size > 0 && `${liveTasks.size} running ${liveTasks.size > 1 ? 'tasks' : 'task'}`,
        researching && 'goal research',
    ].filter((part): part is string => !!part)
    const stopping = stopped.length
        ? `Stops ${stopped.length > 1 ? `${stopped.slice(0, -1).join(', ')} and ${stopped.at(-1)}` : stopped[0]}.`
        : ''
    return (
        <section ref={chat} className="HogsChat" aria-label="Conversation">
            <ChatMessageScrollerProvider
                key={hog}
                autoScroll={false}
                defaultScrollPosition={linkedTarget ? 'start' : 'end'}
                scrollEdgeThreshold={latestDistance}
            >
                <HogChatFollowSent sent={sent} />
                <ChatMessageScroller className="HogsChat__scroller flex-1">
                    <ChatMessageScrollerViewport tabIndex={0} className="HogsChat__transcript">
                        <ChatMessageScrollerContent aria-label="Messages" className="HogsChat__column pt-8 pb-2">
                            {!messages.length && (
                                <div className="HogsChatIntro">
                                    <span className="HogsChatIntro__title">
                                        <HogPortrait topic={snapshot.state.topic} size={24} />
                                        <strong>{snapshot.state.topic.name}</strong>
                                    </span>
                                    <p>
                                        {snapshot.state.topic.mission.trim()
                                            ? 'Ask a question or give me a task. I work on it and report back here.'
                                            : 'Tell me what you want to improve. I set up the goals and checks, then report back here when I find something or need your answer.'}
                                    </p>
                                </div>
                            )}
                            {rows.map((row, index) => {
                                const message = row.messages[0]
                                const event = events.get(message.id)
                                const proposal =
                                    !event && message.proposal
                                        ? snapshot.state.goal_proposals?.[message.proposal]
                                        : undefined
                                const findingCard = event?.kind === 'finding'
                                const waitingLine = message.need?.status === 'open' && !!message.thread && (
                                    <HogNeedWaiting title={requestTitle(row, message.need)} />
                                )
                                const needCard =
                                    message.need &&
                                    message.need.kind !== 'proposal' &&
                                    (waitingLine || (
                                        <HogChatNeed
                                            {...needContext}
                                            need={message.need}
                                            error={answering === message.need.id ? answerError : null}
                                            outcome={message.thread && receipts.get(message.thread)}
                                            replying={replyNeed?.id === message.need.id}
                                            typed={!replyNeed && typedNeed?.id === message.need.id}
                                            bare={findingCard}
                                            answer={answers.get(message.need.id)}
                                            onReply={() => setReplyTarget(message.need?.id)}
                                        />
                                    ))
                                const research =
                                    event?.kind === 'finding' && event.finding.research_task_id
                                        ? snapshot.state.tasks.find(
                                              (task) => task.id === event.finding.research_task_id
                                          )
                                        : undefined
                                const asking =
                                    !!needCard && message.need?.status === 'open' && event?.kind !== 'finding'
                                return (
                                    <ChatMessageScrollerItem
                                        key={row.id}
                                        messageId={row.id}
                                        id={row.id}
                                        tabIndex={-1}
                                        data-selected={targetRow === row.id || undefined}
                                        data-need={asking || undefined}
                                        data-turn={turns[index] || undefined}
                                        data-tapped={tapped === row.id || undefined}
                                        onClick={(event) => {
                                            const target = event.target as HTMLElement
                                            if (!target.closest(TAP_IGNORE)) {
                                                setTapped(tapped === row.id ? undefined : row.id)
                                            }
                                        }}
                                        aria-label={row.changes ? 'Changes' : message.author}
                                        className="group/hogs-turn focus-visible:outline"
                                    >
                                        {newRow === row.id && (
                                            <p className="HogsChatNew" data-attr="hogs-chat-new">
                                                New since your last visit
                                            </p>
                                        )}
                                        {timed[index] && message.at && (
                                            <p className={cn('HogsChatMark', message.fromUser && 'HogsChatMark--end')}>
                                                <HogTime time={message.at} />
                                            </p>
                                        )}
                                        {row.changes ? (
                                            <div className="HogsChatChanges">
                                                <ChatResources
                                                    hog={hog}
                                                    label="Changes"
                                                    entries={row.messages.map((entry) =>
                                                        systemReference(snapshot.state, entry.text, entry.change)
                                                    )}
                                                />
                                            </div>
                                        ) : (
                                            <>
                                                {hasSteps(message) && (
                                                    <HogReplyWork
                                                        project={project}
                                                        hog={hog}
                                                        thread={message.replyThread!}
                                                        run={message.run}
                                                        steps={message.steps}
                                                        seconds={message.workSeconds}
                                                    />
                                                )}
                                                <HogAnswerReveal turn={message.run ?? message.replyThread}>
                                                    {message.fromUser ? (
                                                        <>
                                                            {userParts.get(message.id)!.body && (
                                                                <QuillHumanBubble>
                                                                    <ChatUserText text={message.text} />
                                                                </QuillHumanBubble>
                                                            )}
                                                            {userParts.get(message.id)!.attachments.length > 0 && (
                                                                <div className="HogsChatAttachments">
                                                                    {userParts
                                                                        .get(message.id)!
                                                                        .attachments.map((path) => (
                                                                            <ChatAttachment
                                                                                key={path}
                                                                                hog={hog}
                                                                                path={path}
                                                                                file={files?.find(
                                                                                    (entry) => entry.path === path
                                                                                )}
                                                                            />
                                                                        ))}
                                                                </div>
                                                            )}
                                                        </>
                                                    ) : needCard && event?.kind !== 'finding' ? (
                                                        needCard
                                                    ) : event?.kind === 'finding' ? (
                                                        <HogChatFinding
                                                            id={message.id}
                                                            hog={hog}
                                                            event={event}
                                                            need={message.need}
                                                            showGoal={goalOf(row) !== goalOf(rows[index - 1])}
                                                            resultOf={event.measured && measuredLink(event.measured)}
                                                            next={
                                                                waitingLine ||
                                                                (event.proposal
                                                                    ? proposalCard(event.proposal, message.need, true)
                                                                    : needCard)
                                                            }
                                                            research={
                                                                research && (
                                                                    <HogChatTasks {...taskContext} tasks={[research]} />
                                                                )
                                                            }
                                                        />
                                                    ) : event?.kind === 'result' ? (
                                                        <HogChatResult id={message.id} hog={hog} event={event} />
                                                    ) : event?.kind === 'report' ? (
                                                        <HogChatReport id={message.id} event={event} />
                                                    ) : message.text.trim() &&
                                                      message.text.trim() !== proposal?.step ? (
                                                        <QuillAssistantBubble>
                                                            {message.text.includes('](') ||
                                                            SNAKE_CODE.test(message.text) ? (
                                                                <div className={QUILL_ASSISTANT_PROSE_CLASS}>
                                                                    <LazyLemonMarkdown
                                                                        disableImages="all"
                                                                        disableMentions
                                                                        components={markdown}
                                                                    >
                                                                        {message.text}
                                                                    </LazyLemonMarkdown>
                                                                </div>
                                                            ) : (
                                                                <QuillAssistantMarkdown
                                                                    content={message.text}
                                                                    id={message.id}
                                                                />
                                                            )}
                                                        </QuillAssistantBubble>
                                                    ) : null}
                                                    {proposal &&
                                                        !needCard &&
                                                        (waitingLine || proposalCard(proposal, message.need))}
                                                    {answerStatus.has(message.id) && (
                                                        <p
                                                            className="HogsChatProposal__resolved HogsChatAnswerStatus"
                                                            data-attr="hogs-need-answer-status"
                                                        >
                                                            <IconCheck aria-hidden />
                                                            <span>{answerStatus.get(message.id)}</span>
                                                        </p>
                                                    )}
                                                    {references.get(message.id)?.some((ref) => ref.task) && (
                                                        <HogChatTasks
                                                            {...taskContext}
                                                            tasks={references
                                                                .get(message.id)!
                                                                .flatMap((ref) => (ref.task ? [ref.task] : []))}
                                                        />
                                                    )}
                                                    <ChatResources
                                                        hog={hog}
                                                        entries={[
                                                            ...(references.get(message.id) ?? []).filter(
                                                                (entry) => !entry.task
                                                            ),
                                                            ...row.messages
                                                                .slice(1)
                                                                .map((entry) =>
                                                                    systemReference(
                                                                        snapshot.state,
                                                                        entry.text,
                                                                        entry.change
                                                                    )
                                                                ),
                                                        ]}
                                                    />
                                                    {!asking && (
                                                        <ChatMessageFooter
                                                            className={cn(
                                                                'HogsChatFooter',
                                                                message.fromUser && 'justify-end'
                                                            )}
                                                        >
                                                            {!message.fromUser && message.at && (
                                                                <HogTime time={message.at} />
                                                            )}
                                                            <div className="HogsChatFooter__actions">
                                                                {message.text.trim() && (
                                                                    <QuillCopyButton
                                                                        label="Copy message"
                                                                        value={message.text}
                                                                    />
                                                                )}
                                                                <QuillFooterButton
                                                                    label="Copy message link"
                                                                    onClick={() =>
                                                                        copyChatLink(message.id, 'message link')
                                                                    }
                                                                >
                                                                    <IconLink />
                                                                </QuillFooterButton>
                                                                {message.replyThread && !message.background && (
                                                                    <QuillFooterButton
                                                                        label="Copy thread link"
                                                                        onClick={() =>
                                                                            copyChatLink(
                                                                                message.replyThread!,
                                                                                'thread link'
                                                                            )
                                                                        }
                                                                    >
                                                                        <IconMessage />
                                                                    </QuillFooterButton>
                                                                )}
                                                            </div>
                                                            {message.fromUser && message.at && (
                                                                <HogTime time={message.at} />
                                                            )}
                                                        </ChatMessageFooter>
                                                    )}
                                                </HogAnswerReveal>
                                            </>
                                        )}
                                    </ChatMessageScrollerItem>
                                )
                            })}
                            {waitingThread && (
                                <ChatMessageScrollerItem messageId={`${waitingThread}-work`}>
                                    <HogChatWorking
                                        project={project}
                                        hog={hog}
                                        thread={waitingThread}
                                        revision={snapshot.revision}
                                    />
                                </ChatMessageScrollerItem>
                            )}
                        </ChatMessageScrollerContent>
                    </ChatMessageScrollerViewport>
                    <div className="HogsChatControls">
                        <HogChatLatestButton arrivals={latestArrivals} far={latestDistance} />
                    </div>
                </ChatMessageScroller>
                <div ref={anchorEnd} className="HogsChat__column HogsChat__footer">
                    {missingTarget && (
                        <Callout tone="info" role="status" className="mb-2">
                            <CalloutIcon />
                            <CalloutContent>
                                <CalloutTitle>Message not found</CalloutTitle>
                                <CalloutDescription>
                                    The linked message is not in this chat. It may have been deleted, or the link is out
                                    of date.
                                </CalloutDescription>
                            </CalloutContent>
                            <CalloutClose aria-label="Dismiss" onClick={clearTarget} />
                        </Callout>
                    )}
                    {showBriefing && (
                        <Callout className="mb-2">
                            <CalloutIcon>
                                <IconBell />
                            </CalloutIcon>
                            <CalloutContent>
                                <CalloutTitle>Needs you</CalloutTitle>
                                <CalloutDescription>
                                    {needs.length} {needs.length === 1 ? 'item is' : 'items are'} waiting for your
                                    review.
                                </CalloutDescription>
                            </CalloutContent>
                            <CalloutActions>
                                <Button
                                    size="sm"
                                    variant="outline"
                                    nativeButton={false}
                                    render={<LinkPrimitive to={hogUrl(hog, 'needs')} />}
                                >
                                    Review
                                </Button>
                            </CalloutActions>
                            <CalloutClose aria-label="Not now" onClick={() => setHideBriefing(true)} />
                        </Callout>
                    )}
                    {commandError && !answerError && (
                        <Callout tone="destructive" role="alert" className="mb-2">
                            <CalloutIcon />
                            <CalloutContent>
                                <CalloutDescription>{commandError}</CalloutDescription>
                            </CalloutContent>
                            <CalloutActions>
                                <Button size="sm" variant="outline" onClick={refresh}>
                                    Retry
                                </Button>
                            </CalloutActions>
                        </Callout>
                    )}
                    {budgetUsed &&
                        !snapshot.state.threads.some(
                            (thread) => thread.need?.kind === 'budget' && thread.need.status === 'open'
                        ) && (
                            <Callout tone="warning" role="status" className="mb-2" data-attr="hogs-budget-used">
                                <CalloutIcon />
                                <CalloutContent>
                                    <CalloutDescription>{budgetNotice}</CalloutDescription>
                                </CalloutContent>
                            </Callout>
                        )}
                    <HogNeedsDock
                        requests={dockRequests}
                        holding={workingAfterAnswer}
                        closed={closedCard}
                        noticeFor={noticeFor}
                        onClosedOk={() => {
                            setAnswering(undefined)
                            dismissClosedAnswer()
                        }}
                    />
                    <HogChatComposer
                        stop={
                            stopping ? (
                                <HogButtonCard card={stopping}>
                                    <Button
                                        className="HogsChatComposer__send"
                                        aria-label="Stop work"
                                        variant="secondary"
                                        size="icon"
                                        disabled={commandBusy}
                                        onClick={() => command({ kind: 'StopWork' })}
                                    >
                                        <IconStopFilled className="size-2.5" />
                                    </Button>
                                </HogButtonCard>
                            ) : undefined
                        }
                        key={JSON.stringify([hog, draft])}
                        target={
                            composerNeed && {
                                id: composerNeed.id,
                                label: composerNeed.question,
                                aimed: composerNeed === replyNeed,
                            }
                        }
                        onSent={() => setAnswering(composerNeed?.id)}
                        onClearTarget={() => (replyNeed ? setReplyTarget(undefined) : setUntyped(typedNeed?.id))}
                        hog={hog}
                        project={project}
                        waiting={waiting}
                        draft={draft}
                        starters={
                            messages.length
                                ? []
                                : snapshot.state.topic.mission.trim()
                                  ? [
                                        'What should I do first?',
                                        'Plan the next steps toward the mission',
                                        'Summarize what changed this week',
                                    ]
                                  : [
                                        'Help me choose a goal to work on',
                                        'What can you watch for me?',
                                        'Summarize what changed this week',
                                    ]
                        }
                    />
                </div>
            </ChatMessageScrollerProvider>
        </section>
    )
}
