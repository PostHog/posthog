import type { App } from '@modelcontextprotocol/ext-apps'
import { Check, Copy, ExternalLink, MessageSquare, RefreshCw, Terminal } from 'lucide-react'
import { Component, type ReactNode, useCallback, useEffect, useId, useRef, useState } from 'react'

import {
    Button,
    Card,
    CardContent,
    CardDescription,
    CardHeader,
    CardTitle,
    Field,
    FieldLabel,
    Spinner,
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
import { AppErrorState } from './AppErrorState'

const CHECK_TIMEOUT_MS = 15_000

type CheckState = { state: 'checking' } | { state: 'received' } | { state: 'stopped'; reason: CheckStopReason }

type SendState = 'ready' | 'sending' | 'sent'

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
    const canSendMessages = !!app?.getHostCapabilities()?.message
    const [viewedActions] = useState(() =>
        initialCheck.state === 'received' ? [] : cardActions(initial, { canSendMessages, sendFailed: false })
    )
    const [check, setCheck] = useState(initialCheck)
    const [detected, setDetected] = useState(false)
    const [continueState, setContinueState] = useState<SendState>('ready')
    const [hogSetupState, setHogSetupState] = useState<SendState>('ready')
    const [hogSetupFailed, setHogSetupFailed] = useState(false)
    const [copied, setCopied] = useState<CardAction | null>(null)
    const [manualCopy, setManualCopy] = useState<string | null>(null)
    const manualCopyId = useId()

    useEffect(() => {
        track('mcp_ui_app_get_started_viewed', {
            shell_access: initial.shell_access,
            has_events: initial.has_events,
            checking: initialCheck.state === 'checking',
            actions: viewedActions,
        })
    }, [track, initial.shell_access, initial.has_events, initialCheck, viewedActions])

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
            track('mcp_ui_app_get_started_check_stopped', { reason })
        },
        [track]
    )

    const restartChecks = useFirstEventWatch({
        app,
        projectId: initial.project_id,
        conversationId: initial.conversation_id,
        issuedAt: Date.parse(initial.issued_at),
        initialCheck,
        onFirstEvent,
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

    const continueInChat = async (): Promise<void> => {
        setContinueState('sending')
        const sent = await sendToChat(
            app,
            `PostHog project ${initial.project_id} received its first event. Show me what it captured.`
        )
        setContinueState(sent ? 'sent' : 'ready')
        track('mcp_ui_app_get_started_action_clicked', { action: 'continue_in_chat', sent })
    }

    const askToRunHogSetup = async (message: string): Promise<void> => {
        setHogSetupState('sending')
        const sent = await sendToChat(app, message)
        setHogSetupState(sent ? 'sent' : 'ready')
        if (!sent) {
            setHogSetupFailed(true)
        }
        track('mcp_ui_app_get_started_action_clicked', { action: 'run_hog_setup', sent })
    }

    const details: Record<CardAction, string> = {
        run_hog_setup: "Claude runs hog setup in your app's folder.",
        copy_hog_prompt:
            "Paste it into a coding agent, such as Claude Code, in your app's folder. The agent runs hog setup.",
        connect_github: 'The setup agent then opens a pull request that adds PostHog to your repository.',
        copy_snippet: 'Paste it into the <head> of your site. It includes your project token.',
    }

    const actionButton = (action: CardAction): ReactNode => {
        const hogSetupMessage = initial.hog_setup_message
        if (action === 'run_hog_setup' && hogSetupMessage) {
            return (
                <Button
                    variant="primary"
                    size="sm"
                    className="self-start"
                    loading={hogSetupState === 'sending'}
                    disabled={hogSetupState === 'sent'}
                    onClick={() => void askToRunHogSetup(hogSetupMessage)}
                >
                    <Terminal className="h-3.5 w-3.5" />
                    {hogSetupState === 'sent' ? 'Added to the chat' : 'Ask Claude to run hog setup'}
                </Button>
            )
        }
        const url = initial.github_connect_url
        if (action === 'connect_github' && url) {
            return (
                <Button
                    variant="outline"
                    size="sm"
                    className="self-start"
                    render={<a href={url} target="_blank" rel="noreferrer" />}
                    onClick={(event) => {
                        event.preventDefault()
                        openLink(url)
                        track('mcp_ui_app_get_started_action_clicked', { action })
                    }}
                >
                    <ExternalLink className="h-3.5 w-3.5" />
                    Connect GitHub
                </Button>
            )
        }
        const isPrompt = action === 'copy_hog_prompt'
        return (
            <Button
                variant="outline"
                size="sm"
                className="self-start"
                onClick={() => void copy(action, isPrompt ? initial.hog_prompt : initial.snippet)}
            >
                {copied === action ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />}
                {copied === action ? 'Copied' : isPrompt ? 'Copy setup prompt' : 'Copy snippet'}
            </Button>
        )
    }

    return (
        <div className="p-4">
            <Card>
                <CardHeader>
                    <CardTitle>Set up PostHog</CardTitle>
                    <CardDescription>Project {initial.project_name}</CardDescription>
                </CardHeader>
                <CardContent className="flex flex-col gap-3">
                    <FirstEventStatus check={check} onCheckAgain={checkAgain} />
                    {detected && canSendMessages ? (
                        <Button
                            variant="primary"
                            size="sm"
                            className="self-start"
                            loading={continueState === 'sending'}
                            disabled={continueState === 'sent'}
                            onClick={() => void continueInChat()}
                        >
                            <MessageSquare className="h-3.5 w-3.5" />
                            {continueState === 'sent' ? 'Sent to the chat' : 'Continue in chat'}
                        </Button>
                    ) : null}
                    {check.state === 'received'
                        ? null
                        : cardActions(initial, { canSendMessages, sendFailed: hogSetupFailed }).map((action) => (
                              <div key={action} className="flex flex-col gap-1">
                                  {actionButton(action)}
                                  <Text size="xs" variant="muted">
                                      {details[action]}
                                  </Text>
                              </div>
                          ))}
                    {manualCopy ? (
                        <Field>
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
                </CardContent>
            </Card>
        </div>
    )
}

function FirstEventStatus({ check, onCheckAgain }: { check: CheckState; onCheckAgain: () => void }): JSX.Element {
    if (check.state === 'received') {
        return (
            <div role="status" className="flex items-center gap-2 text-sm text-success-foreground">
                <Check className="h-4 w-4" />
                <span>PostHog received the first event.</span>
            </div>
        )
    }
    if (check.state === 'checking') {
        return (
            <div role="status" className="flex items-center gap-2 text-sm text-muted-foreground">
                <Spinner />
                <span>Waiting for the first event</span>
            </div>
        )
    }
    if (check.reason === 'unsupported' || check.reason === 'other_project') {
        return (
            <Text size="sm" variant="muted" role="status">
                Ask Claude to check whether the first event arrived.
            </Text>
        )
    }
    return (
        <div className="flex flex-col gap-2">
            <Text size="sm" variant="muted" role="status">
                Stopped checking for the first event.
            </Text>
            <Button variant="outline" size="sm" className="self-start" onClick={onCheckAgain}>
                <RefreshCw className="h-3.5 w-3.5" />
                Check again
            </Button>
        </div>
    )
}

function useFirstEventWatch({
    app,
    projectId,
    conversationId,
    issuedAt,
    initialCheck,
    onFirstEvent,
    onStop,
}: {
    app: App | null
    projectId: number
    conversationId: string | null
    issuedAt: number
    initialCheck: CheckState
    onFirstEvent: (afterWaiting: boolean) => void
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
    }, [app, projectId, conversationId, issuedAt, initialCheck, onFirstEvent, onStop])

    return useCallback(() => watchRef.current?.checkAgain(), [])
}

async function checkFirstEvent(app: App, conversationId: string | null): Promise<CheckAnswer> {
    const result = await app.callServerTool(firstEventCheckCall(conversationId), { timeout: CHECK_TIMEOUT_MS })
    return {
        card: parseToolResultContent<GetStartedCardData>(result.structuredContent, result._meta),
        isError: result.isError,
    }
}
