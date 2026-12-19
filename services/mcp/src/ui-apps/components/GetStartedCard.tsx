import type { App } from '@modelcontextprotocol/ext-apps'
import { Check, Copy, ExternalLink, MessageSquare, RefreshCw, Terminal } from 'lucide-react'
import { Component, Fragment, type ReactNode, useCallback, useEffect, useId, useRef, useState } from 'react'

import {
    Button,
    cn,
    Collapsible,
    CollapsibleContent,
    CollapsibleTrigger,
    Field,
    FieldLabel,
    Text,
    Textarea,
} from '@posthog/quill'

import { capture } from '../analytics/posthog'
import {
    type CardAction,
    cardActions,
    type CheckAnswer,
    checksFirstEvent,
    type CheckStopReason,
    firstEventCheckCall,
    FirstEventWatch,
    type GetStartedCardData,
    sendToChat,
} from '../apps/get-started-card'
import { parseToolResultContent } from '../hooks/useToolResult'
import magnifyingGlassHedgehog from '../images/hedgehogs/magnifying-glass.png?inline'
import mailboxHedgehog from '../images/hedgehogs/mailbox.png?inline'
import sleepyHedgehog from '../images/hedgehogs/sleepy.png?inline'
import successHedgehog from '../images/hedgehogs/success.png?inline'
import { AppErrorState } from './AppErrorState'

const CHECK_TIMEOUT_MS = 15_000
const ASK_AGAIN_AFTER_MS = 5_000

type CheckState = { state: 'checking' } | { state: 'received' } | { state: 'stopped'; reason: CheckStopReason }

type Scene = 'waiting' | 'arrived' | 'received' | 'stopped' | 'check_failed' | 'other_project' | 'cant_check'

type ChatAction = 'run_hog_setup' | 'continue_in_chat' | 'ask_to_check'

type SendState = 'ready' | 'sending' | 'sent'

type Emphasis = 'lead' | 'beside' | 'other'

const STOPPED_SCENES: Record<CheckStopReason, Scene> = {
    time_limit: 'stopped',
    errors: 'check_failed',
    other_project: 'other_project',
    unsupported: 'cant_check',
}

const HEDGEHOGS: Record<Scene, string> = {
    waiting: mailboxHedgehog,
    arrived: successHedgehog,
    received: successHedgehog,
    stopped: sleepyHedgehog,
    check_failed: sleepyHedgehog,
    other_project: magnifyingGlassHedgehog,
    cant_check: magnifyingGlassHedgehog,
}

const HEDGEHOG_MOTION: Partial<Record<Scene, string>> = {
    waiting: 'motion-safe:animate-get-started-bob',
    arrived: 'motion-safe:animate-get-started-pop',
}

const TITLES: Record<Scene, string> = {
    waiting: 'Waiting for your first event',
    arrived: 'First event received',
    received: 'First event received',
    stopped: 'No event yet',
    check_failed: "Couldn't check for your first event",
    other_project: 'Waiting for your first event',
    cant_check: 'Waiting for your first event',
}

export type Track = (event: string, properties?: Record<string, unknown>) => void

export function trackerFor(card: GetStartedCardData): Track {
    return (event, properties = {}) =>
        capture(event, { ...properties, project_id: String(card.project_id), $groups: card.analytics_groups })
}

export class CardErrorBoundary extends Component<{ track: Track; children: ReactNode }, { failed: boolean }> {
    state = { failed: false }

    static getDerivedStateFromError(): { failed: boolean } {
        return { failed: true }
    }

    componentDidCatch(error: Error): void {
        this.props.track('mcp_ui_app_get_started_render_failed', { error_name: error.name })
    }

    render(): ReactNode {
        if (this.state.failed) {
            return <AppErrorState message="Couldn't show the setup options. The same steps are in the chat." />
        }
        return this.props.children
    }
}

function initialCheckState(card: GetStartedCardData, app: App | null): CheckState {
    if (card.has_events) {
        return { state: 'received' }
    }
    if (!app?.getHostCapabilities()?.serverTools) {
        return { state: 'stopped', reason: 'unsupported' }
    }
    return checksFirstEvent(card, Date.now()) ? { state: 'checking' } : { state: 'stopped', reason: 'time_limit' }
}

function sceneFor(check: CheckState, detected: boolean): Scene {
    if (check.state === 'checking') {
        return 'waiting'
    }
    if (check.state === 'received') {
        return detected ? 'arrived' : 'received'
    }
    return STOPPED_SCENES[check.reason]
}

export function GetStartedCard({
    initial,
    app,
    openLink,
}: {
    initial: GetStartedCardData
    app: App | null
    openLink: (url: string) => void
}): JSX.Element {
    const [track] = useState(() => trackerFor(initial))
    const [initialCheck] = useState(() => initialCheckState(initial, app))
    const [canSendMessages] = useState(() => !!app?.getHostCapabilities()?.message)
    const [actions] = useState(() => cardActions(initial, { canSendMessages }))
    const [check, setCheck] = useState(initialCheck)
    const [detected, setDetected] = useState(false)
    const [projectMoved, setProjectMoved] = useState(false)
    const [chatSends, setChatSends] = useState<Partial<Record<ChatAction, SendState>>>({})
    const [failedSend, setFailedSend] = useState<ChatAction | null>(null)
    const [copied, setCopied] = useState<CardAction | null>(null)
    const [manualCopy, setManualCopy] = useState<string | null>(null)
    const manualCopyId = useId()
    const otherWaysTracked = useRef(false)

    useEffect(() => {
        if (chatSends.ask_to_check !== 'sent') {
            return
        }
        const timer = window.setTimeout(
            () => setChatSends((sends) => ({ ...sends, ask_to_check: 'ready' })),
            ASK_AGAIN_AFTER_MS
        )
        return () => window.clearTimeout(timer)
    }, [chatSends.ask_to_check])

    useEffect(() => {
        track('mcp_ui_app_get_started_viewed', {
            shell_access: initial.shell_access,
            has_events: initial.has_events,
            checking: initialCheck.state === 'checking',
            actions: initialCheck.state === 'received' ? [] : actions,
        })
    }, [track, initial.shell_access, initial.has_events, initialCheck, actions])

    const onFirstEvent = useCallback(
        (afterWaiting: boolean) => {
            setCheck({ state: 'received' })
            setDetected(true)
            track('mcp_ui_app_get_started_first_event_detected', { after_waiting: afterWaiting })
            if (app?.getHostCapabilities()?.updateModelContext) {
                app.updateModelContext({
                    content: [
                        {
                            type: 'text',
                            text: `PostHog project ${initial.project_id} received its first event, so event queries can return rows.`,
                        },
                    ],
                }).catch(() => {})
            }
        },
        [app, track, initial.project_id]
    )

    const onStop = useCallback(
        (reason: CheckStopReason) => {
            setCheck({ state: 'stopped', reason })
            if (reason === 'other_project') {
                setProjectMoved(true)
                setFailedSend(null)
                setManualCopy(null)
            }
            track('mcp_ui_app_get_started_check_stopped', { reason })
        },
        [track]
    )

    const onBackOnProject = useCallback(() => setProjectMoved(false), [])

    const restartChecks = useFirstEventWatch({
        app,
        projectId: initial.project_id,
        conversationId: initial.conversation_id,
        issuedAt: Date.parse(initial.issued_at),
        initialCheck,
        onFirstEvent,
        onBackOnProject,
        onStop,
    })

    const checkAgain = (): void => {
        setCheck({ state: 'checking' })
        restartChecks()
        track('mcp_ui_app_get_started_action_clicked', { action: 'check_again' })
    }

    const copy = async (action: CardAction, text: string): Promise<void> => {
        let ok = true
        try {
            await navigator.clipboard.writeText(text)
        } catch {
            ok = false
        }
        setCopied(ok ? action : null)
        setManualCopy(ok ? null : text)
        track('mcp_ui_app_get_started_action_clicked', { action, copied: ok })
    }

    const sendInChat = async (action: ChatAction, text: string): Promise<void> => {
        setFailedSend(null)
        setChatSends((sends) => ({ ...sends, [action]: 'sending' }))
        const sent = await sendToChat(app, text)
        setChatSends((sends) => ({ ...sends, [action]: sent ? 'sent' : 'ready' }))
        setFailedSend(sent ? null : action)
        track('mcp_ui_app_get_started_action_clicked', { action, sent })
    }

    const scene = sceneFor(check, detected)
    const [lead, ...others] = actions
    const showInstall = check.state !== 'received' && !projectMoved

    const details: Partial<Record<Scene, string>> = {
        other_project: `This chat now uses another project. Switch back to ${initial.project_name}.`,
        cant_check: canSendMessages ? undefined : 'Ask Claude to check whether the first event arrived.',
    }

    const captions: Partial<Record<CardAction, string>> = {
        copy_hog_prompt: "Paste the setup prompt into a coding agent, like Claude Code, in your app's folder.",
        copy_snippet: "Paste the snippet into your website's <head>.",
    }

    const actionButton = (action: CardAction, emphasis: Emphasis): ReactNode => {
        const variant = emphasis === 'lead' ? 'primary' : 'outline'
        const size = emphasis === 'other' ? 'xs' : 'sm'
        const hogSetupMessage = initial.hog_setup_message
        if (action === 'run_hog_setup' && hogSetupMessage) {
            return (
                <ChatButton
                    state={chatSends.run_hog_setup}
                    variant={variant}
                    size={size}
                    icon={<Terminal />}
                    onClick={() => void sendInChat('run_hog_setup', hogSetupMessage)}
                >
                    Ask Claude to run hog setup
                </ChatButton>
            )
        }
        const url = initial.github_connect_url
        if (action === 'connect_github' && url) {
            return (
                <Button
                    variant={variant}
                    size={size}
                    className="no-underline"
                    render={<a href={url} target="_blank" rel="noreferrer" />}
                    onClick={(event) => {
                        event.preventDefault()
                        openLink(url)
                        track('mcp_ui_app_get_started_action_clicked', { action })
                    }}
                >
                    <ExternalLink />
                    Connect GitHub
                </Button>
            )
        }
        const isPrompt = action === 'copy_hog_prompt'
        return (
            <Button
                variant={variant}
                size={size}
                onClick={() => void copy(action, isPrompt ? initial.hog_prompt : initial.snippet)}
            >
                {copied === action ? <Check /> : <Copy />}
                {copied === action ? 'Copied' : isPrompt ? 'Copy setup prompt' : 'Copy snippet'}
            </Button>
        )
    }

    const recovery =
        scene === 'stopped' || scene === 'check_failed' || scene === 'other_project' ? (
            <Button variant="outline" size="sm" onClick={checkAgain}>
                <RefreshCw />
                Check again
            </Button>
        ) : scene === 'cant_check' && canSendMessages ? (
            <ChatButton
                state={chatSends.ask_to_check}
                variant="outline"
                size="sm"
                icon={<MessageSquare />}
                onClick={() =>
                    void sendInChat(
                        'ask_to_check',
                        `Check whether PostHog project ${initial.project_id} received its first event.`
                    )
                }
            >
                Ask Claude to check
            </ChatButton>
        ) : null

    return (
        <div className="flex flex-col items-center gap-3 px-6 pt-5 pb-4 text-center">
            <Hedgehog scene={scene} />
            <div role="status" aria-live="polite" className="flex flex-col items-center gap-1">
                <Text size="base" weight="semibold">
                    {TITLES[scene]}
                </Text>
                {details[scene] ? (
                    <Text size="sm" variant="muted">
                        {details[scene]}
                    </Text>
                ) : null}
            </div>
            {scene === 'arrived' && canSendMessages ? (
                <ChatButton
                    state={chatSends.continue_in_chat}
                    variant="primary"
                    size="sm"
                    icon={<MessageSquare />}
                    onClick={() =>
                        void sendInChat(
                            'continue_in_chat',
                            `PostHog project ${initial.project_id} received its first event. Show me what it captured.`
                        )
                    }
                >
                    See what was captured
                </ChatButton>
            ) : null}
            {(showInstall && lead) || recovery ? (
                <div className="flex flex-col items-center gap-1.5">
                    <div className="flex flex-wrap items-center justify-center gap-2">
                        {showInstall && lead ? actionButton(lead, 'lead') : null}
                        {showInstall && failedSend === 'run_hog_setup'
                            ? actionButton('copy_hog_prompt', 'beside')
                            : null}
                        {recovery}
                    </div>
                    {showInstall && lead && captions[lead] ? (
                        <Text size="xs" variant="muted">
                            {captions[lead]}
                        </Text>
                    ) : null}
                </div>
            ) : null}
            {failedSend ? (
                <Text size="xs" role="alert" className="text-destructive-foreground">
                    {failedSend === 'run_hog_setup'
                        ? "Couldn't send it to the chat. Copy the setup prompt and paste it into the chat instead."
                        : "Couldn't send it to the chat. Try again."}
                </Text>
            ) : null}
            {showInstall && others.length > 0 ? (
                <Collapsible
                    className="flex flex-col items-center bg-transparent"
                    onOpenChange={(open) => {
                        if (open && !otherWaysTracked.current) {
                            otherWaysTracked.current = true
                            track('mcp_ui_app_get_started_other_ways_opened')
                        }
                    }}
                >
                    <CollapsibleTrigger className="w-auto bg-transparent text-muted-foreground hover:bg-transparent">
                        Other ways to install
                    </CollapsibleTrigger>
                    <CollapsibleContent>
                        <div className="flex flex-col items-center gap-1.5 pt-2">
                            <div className="flex flex-wrap items-center justify-center gap-2">
                                {others.map((action) => (
                                    <Fragment key={action}>{actionButton(action, 'other')}</Fragment>
                                ))}
                            </div>
                            {others.map((action) =>
                                captions[action] ? (
                                    <Text key={action} size="xs" variant="muted" render={<span />}>
                                        {captions[action]}
                                    </Text>
                                ) : null
                            )}
                        </div>
                    </CollapsibleContent>
                </Collapsible>
            ) : null}
            {manualCopy ? (
                <Field className="w-full text-left">
                    <FieldLabel htmlFor={manualCopyId}>
                        The browser blocked copying. Select the text below and copy it.
                    </FieldLabel>
                    <Textarea
                        id={manualCopyId}
                        readOnly
                        value={manualCopy}
                        rows={6}
                        onFocus={(event) => event.currentTarget.select()}
                        className="font-mono text-xs"
                    />
                </Field>
            ) : null}
        </div>
    )
}

function Hedgehog({ scene }: { scene: Scene }): JSX.Element {
    return (
        <div aria-hidden className="relative flex h-24 w-24 shrink-0 items-center justify-center">
            {scene === 'waiting' ? (
                <>
                    <span className="absolute inset-2.5 rounded-full border border-info-foreground/50 motion-safe:animate-radar" />
                    <span className="absolute inset-2.5 rounded-full border border-info-foreground/40 motion-safe:animate-radar motion-safe:[animation-delay:-1s] motion-reduce:hidden" />
                </>
            ) : (
                <span
                    className={cn(
                        'absolute inset-0 rounded-full',
                        scene === 'arrived' || scene === 'received' ? 'bg-success/70' : 'bg-fill-expanded'
                    )}
                />
            )}
            <img
                src={HEDGEHOGS[scene]}
                alt=""
                className={cn('relative h-[84px] w-[84px] object-contain', HEDGEHOG_MOTION[scene])}
            />
        </div>
    )
}

function ChatButton({
    state = 'ready',
    variant,
    size,
    icon,
    onClick,
    children,
}: {
    state?: SendState
    variant: 'primary' | 'outline'
    size: 'sm' | 'xs'
    icon: ReactNode
    onClick: () => void
    children: ReactNode
}): JSX.Element {
    const sent = state === 'sent'
    return (
        <Button
            variant={sent ? 'outline' : variant}
            size={size}
            loading={state === 'sending'}
            disabled={sent}
            onClick={onClick}
        >
            {sent ? <Check /> : icon}
            {sent ? 'Added to the chat' : children}
        </Button>
    )
}

function useFirstEventWatch({
    app,
    projectId,
    conversationId,
    issuedAt,
    initialCheck,
    onFirstEvent,
    onBackOnProject,
    onStop,
}: {
    app: App | null
    projectId: number
    conversationId: string | null
    issuedAt: number
    initialCheck: CheckState
    onFirstEvent: (afterWaiting: boolean) => void
    onBackOnProject: () => void
    onStop: (reason: CheckStopReason) => void
}): () => void {
    const watchRef = useRef<FirstEventWatch | null>(null)

    useEffect(() => {
        if (!app) {
            return
        }
        const watch = new FirstEventWatch(
            {
                check: () => checkFirstEvent(app, conversationId),
                isHidden: () => document.visibilityState === 'hidden',
                onFirstEvent,
                onBackOnProject,
                onStop,
            },
            projectId
        )
        watchRef.current = watch
        if (initialCheck.state === 'checking') {
            watch.start(issuedAt)
        } else if (initialCheck.state === 'stopped' && initialCheck.reason === 'time_limit') {
            watch.startAfterWindow()
        }
        const onVisibilityChange = (): void => watch.visibilityChanged()
        document.addEventListener('visibilitychange', onVisibilityChange)
        return () => {
            document.removeEventListener('visibilitychange', onVisibilityChange)
            watch.dispose()
            watchRef.current = null
        }
    }, [app, projectId, conversationId, issuedAt, initialCheck, onFirstEvent, onBackOnProject, onStop])

    return useCallback(() => watchRef.current?.checkAgain(), [])
}

async function checkFirstEvent(app: App, conversationId: string | null): Promise<CheckAnswer> {
    const result = await app.callServerTool(firstEventCheckCall(conversationId), { timeout: CHECK_TIMEOUT_MS })
    return {
        card: parseToolResultContent<GetStartedCardData>(result.structuredContent, result._meta),
        isError: result.isError,
    }
}
