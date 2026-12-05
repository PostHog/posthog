import './hogChat.scss'

import { useActions, useValues } from 'kea'
import { router } from 'kea-router'
import { useEffect, useRef, useState } from 'react'

import { IconArrowRight, IconBell, IconInfo, IconMessage, IconStopFilled } from '@posthog/icons'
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
    ChatMessageScrollerButton,
    ChatMessageScrollerContent,
    ChatMessageScrollerItem,
    ChatMessageScrollerProvider,
    ChatMessageScrollerViewport,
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
import { ChatUserText, splitUserText, useChatMarkdown } from './chatMarkdown'
import { chatReferences } from './chatReferences'
import { ChatResources } from './ChatResources'
import { HogAnswerReveal } from './HogAnswerReveal'
import { budgetUsedNotice } from './hogBudget'
import { hogBudgetLogic } from './hogBudgetLogic'
import { HogChatActivity } from './HogChatActivity'
import { HogChatComposer } from './HogChatComposer'
import { HogChatRun } from './HogChatRun'
import { HogChatTasks } from './HogChatTasks'
import { hogCommandLogic } from './hogCommandLogic'
import { hogFilesLogic } from './hogFilesLogic'
import { HogLoadError } from './HogLoadError'
import { hogLogic } from './hogLogic'
import { HogPortrait } from './HogPortrait'
import { HogReplyWork } from './HogReplyWork'
import { hogUrl, sectionItems } from './hogSections'
import { hogSettingsLogic } from './hogSettingsLogic'
import { HogSetupCard } from './HogSetupCard'
import { hogsLogic } from './hogsLogic'
import { HogTime } from './HogTime'
import { HogTranscriptSkeleton } from './HogTranscriptSkeleton'
import { HogTurnWork } from './HogTurnWork'
import { HogWorkReadingContext } from './hogWorkReading'
import { emptyWork } from './runLog'

function inertWhenHidden(active: boolean): Record<string, string | undefined> {
    return { inert: active ? undefined : '' }
}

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
    const { loaded, snapshot, state, messages, liveTasks, setups } = useValues(hogLogic({ project, hog }))
    const { budget, reached: budgetUsed } = useValues(hogBudgetLogic({ project, hog }))
    const { openSettings } = useActions(hogSettingsLogic({ project, hog }))
    const commandLogic = hogCommandLogic({ project, hog, intent: 'conversation' })
    const { busy: commandBusy, error: commandError } = useValues(commandLogic)
    const { runCommand } = useActions(commandLogic)
    const filesLogic = hogFilesLogic({ project, hog })
    const { entries: files } = useValues(filesLogic)
    const { requestHogFiles } = useActions(filesLogic)
    const [hideBriefing, setHideBriefing] = useState(false)
    const [readingSince, setReadingSince] = useState<string>()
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
    const chat = useRef<HTMLElement>(null)
    const lastTarget = useRef<string>()
    useEffect(() => {
        if (target && target !== lastTarget.current) {
            const row = document.getElementById(target)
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
    }, [hog, lastId, target])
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
    const openSetups = new Set([...setups.values()].flatMap((entry) => (entry.proposal ? [entry.thread.id] : [])))
    const needs = sectionItems(snapshot.state, 'needs').filter(
        (item) => item.id !== session?.id && !openSetups.has(item.id)
    )
    const weekStart = budget?.week_start ?? ''
    const budgetNotice = budget
        ? (messages.findLast((message) => message.system && (message.at ?? '') >= weekStart)?.text ??
          budgetUsedNotice(budget.resets_at))
        : ''
    const showBriefing = needs.length > 0 && !hideBriefing
    const approval = session?.column === 'NeedsYou' && session.action ? { task: session, action: session.action } : null
    const markReading = (): void => setReadingSince(lastId)
    const linkedTarget = messages.some((message) => message.id === target) ? target : undefined
    const missingTarget = !!target && !linkedTarget
    const clearTarget = (): void => {
        router.actions.replace(
            router.values.location.pathname,
            Object.fromEntries(Object.entries(searchParams).filter(([key]) => key !== 'item'))
        )
    }
    const waitingThread = messages.filter((message) => message.waiting).at(-1)?.thread
    const waiting = Boolean(waitingThread)
    const activeSession = snapshot.state.tasks.find(
        (task) => task.assignment === 'ChatAnswer' && task.from_thread === waitingThread && liveTasks.has(task.id)
    )
    return (
        <section ref={chat} className="HogsChat" aria-label="Conversation">
            <HogWorkReadingContext.Provider value={markReading}>
                <ChatMessageScrollerProvider
                    autoScroll={!linkedTarget && readingSince !== lastId}
                    defaultScrollPosition={linkedTarget ? 'start' : 'end'}
                >
                    <ChatMessageScroller className="HogsChat__scroller flex-1">
                        <ChatMessageScrollerViewport tabIndex={0} className="HogsChat__transcript">
                            <ChatMessageScrollerContent aria-label="Messages" className="HogsChat__column pt-8 pb-4">
                                {!messages.length && (
                                    <div className="HogsChatIntro">
                                        <span className="HogsChatIntro__title">
                                            <HogPortrait topic={snapshot.state.topic} size={24} />
                                            <strong>{snapshot.state.topic.name}</strong>
                                        </span>
                                        <p>
                                            Ask a question or hand it something to do. It works on it and reports back
                                            here.
                                        </p>
                                    </div>
                                )}
                                {messages.map((message) => (
                                    <ChatMessageScrollerItem
                                        key={message.id}
                                        messageId={message.id}
                                        id={message.id}
                                        tabIndex={-1}
                                        data-selected={target === message.id || undefined}
                                        aria-label={message.author}
                                        className="group/hogs-turn focus-visible:outline"
                                    >
                                        {message.replyThread && !message.system && (
                                            <HogReplyWork
                                                project={project}
                                                hog={hog}
                                                thread={message.replyThread}
                                                run={message.run}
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
                                                            {userParts.get(message.id)!.attachments.map((path) => (
                                                                <ChatAttachment
                                                                    key={path}
                                                                    hog={hog}
                                                                    path={path}
                                                                    file={files?.find((entry) => entry.path === path)}
                                                                />
                                                            ))}
                                                        </div>
                                                    )}
                                                </>
                                            ) : message.system ? (
                                                <p className="HogsChatSystem">
                                                    <IconInfo />
                                                    <span>{message.text}</span>
                                                </p>
                                            ) : (
                                                <>
                                                    <QuillAssistantBubble>
                                                        {message.text.includes('](') ? (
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
                                                </>
                                            )}
                                            <ChatMessageFooter
                                                className={
                                                    message.fromUser ? 'HogsChatFooter justify-end' : 'HogsChatFooter'
                                                }
                                            >
                                                {message.fromUser ? null : message.at ? (
                                                    <HogTime time={message.at} />
                                                ) : null}
                                                <div className="HogsChatFooter__actions">
                                                    <QuillCopyButton label="Copy message" value={message.text} />
                                                    <QuillFooterButton
                                                        label="Copy message link"
                                                        onClick={() => copyChatLink(message.id, 'message link')}
                                                    >
                                                        <IconLink />
                                                    </QuillFooterButton>
                                                    {message.replyThread && (
                                                        <QuillFooterButton
                                                            label="Copy thread link"
                                                            onClick={() =>
                                                                copyChatLink(message.replyThread!, 'thread link')
                                                            }
                                                        >
                                                            <IconMessage />
                                                        </QuillFooterButton>
                                                    )}
                                                </div>
                                                {message.fromUser && message.at && <HogTime time={message.at} />}
                                            </ChatMessageFooter>
                                            {setups.has(message.id) && (
                                                <HogSetupCard
                                                    key={setups.get(message.id)!.thread.id}
                                                    project={project}
                                                    hog={hog}
                                                    entry={setups.get(message.id)!}
                                                />
                                            )}
                                            {references.get(message.id)?.some((ref) => ref.task) && (
                                                <HogChatTasks
                                                    hog={hog}
                                                    live={liveTasks}
                                                    state={state}
                                                    tasks={references
                                                        .get(message.id)!
                                                        .flatMap((ref) => (ref.task ? [ref.task] : []))}
                                                />
                                            )}
                                            <ChatResources
                                                hog={hog}
                                                entries={(references.get(message.id) ?? []).filter(
                                                    (entry) => !entry.task
                                                )}
                                            />
                                        </HogAnswerReveal>
                                    </ChatMessageScrollerItem>
                                ))}
                                {waitingThread && (
                                    <ChatMessageScrollerItem messageId={`${waitingThread}-work`}>
                                        {activeSession ? (
                                            <HogTurnWork
                                                work={emptyWork()}
                                                live
                                                status={activeSession.worker || undefined}
                                            />
                                        ) : (
                                            <HogChatActivity
                                                key={waitingThread}
                                                project={project}
                                                hog={hog}
                                                thread={waitingThread}
                                                revision={snapshot.revision}
                                            />
                                        )}
                                    </ChatMessageScrollerItem>
                                )}
                            </ChatMessageScrollerContent>
                        </ChatMessageScrollerViewport>
                        <ChatMessageScrollerButton
                            render={(props, scroller) => (
                                <Button {...props} {...inertWhenHidden(scroller.active)} variant="outline" size="sm" />
                            )}
                        >
                            <IconArrowRight className="rotate-90" />
                            Latest
                        </ChatMessageScrollerButton>
                    </ChatMessageScroller>
                </ChatMessageScrollerProvider>
            </HogWorkReadingContext.Provider>
            <div className="HogsChat__column HogsChat__footer">
                {missingTarget && (
                    <Callout tone="info" role="status" className="mb-2">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutTitle>Message not found</CalloutTitle>
                            <CalloutDescription>
                                The linked message is not in this chat. It may have been deleted, or the link is out of
                                date.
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
                                {needs.length} {needs.length === 1 ? 'item is' : 'items are'} waiting for your review.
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
                {approval && (
                    <Callout tone="warning" className="mb-2">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutTitle>The agent asks for your OK</CalloutTitle>
                            <CalloutDescription>{approval.action.label}</CalloutDescription>
                        </CalloutContent>
                        <CalloutActions>
                            <Button
                                size="sm"
                                variant="primary"
                                disabled={commandBusy}
                                onClick={() =>
                                    runCommand({
                                        kind: 'Approve',
                                        task: approval.task.id,
                                        expected_review: approval.task.review_version ?? 0,
                                        edited_draft: null,
                                        always: false,
                                        rule_id: crypto.randomUUID(),
                                    })
                                }
                            >
                                Approve
                            </Button>
                            <Button
                                size="sm"
                                variant="outline"
                                disabled={commandBusy}
                                onClick={() =>
                                    runCommand({
                                        kind: 'SendBack',
                                        task: approval.task.id,
                                        expected_review: approval.task.review_version ?? 0,
                                        note: 'Declined.',
                                    })
                                }
                            >
                                Decline
                            </Button>
                        </CalloutActions>
                    </Callout>
                )}
                {commandError && (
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
                {budgetUsed && (
                    <Callout tone="warning" role="status" className="mb-2" data-attr="hogs-budget-used">
                        <CalloutIcon />
                        <CalloutContent>
                            <CalloutDescription>{budgetNotice}</CalloutDescription>
                        </CalloutContent>
                        <CalloutActions>
                            <Button
                                size="sm"
                                variant="outline"
                                data-attr="hogs-budget-change"
                                onClick={() => openSettings('budget')}
                            >
                                Change budget
                            </Button>
                        </CalloutActions>
                    </Callout>
                )}
                <HogChatComposer
                    stop={
                        waiting &&
                        (activeSession ? (
                            <Button
                                className="HogsChatComposer__send"
                                aria-label="Stop answering"
                                tooltip="Stop answering"
                                variant="secondary"
                                size="icon"
                                disabled={commandBusy}
                                onClick={() => runCommand({ kind: 'MoveTask', task: activeSession.id, column: 'Done' })}
                            >
                                <IconStopFilled className="size-2.5" />
                            </Button>
                        ) : (
                            <HogChatRun
                                thread={waitingThread!}
                                key={waitingThread}
                                project={project}
                                hog={hog}
                                refresh={refresh}
                            />
                        ))
                    }
                    key={JSON.stringify([hog, draft])}
                    hog={hog}
                    project={project}
                    waiting={waiting}
                    draft={draft}
                    starters={
                        messages.length
                            ? []
                            : [
                                  'What should I do first?',
                                  'Plan the next steps toward the mission',
                                  'Summarize what changed this week',
                              ]
                    }
                />
            </div>
        </section>
    )
}
