import type { App } from '@modelcontextprotocol/ext-apps'
import { Check, Copy, ExternalLink } from 'lucide-react'
import { Component, type ErrorInfo, type ReactNode, useCallback, useEffect, useRef, useState } from 'react'

import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Spinner } from '@posthog/quill'

import { capture } from '../analytics/posthog'
import {
    type CardAction,
    cardActions,
    FIRST_EVENT_POLL_INTERVAL_MS,
    FIRST_EVENT_POLL_LIMIT_MS,
    type GetStartedCardData,
    readHasEvents,
} from '../apps/get-started-card'

const FIRST_EVENT_MESSAGE = 'PostHog received the first event from my app.'

export type Track = (event: string, properties?: Record<string, unknown>) => void

export function trackerFor(card: GetStartedCardData): Track {
    return (event, properties = {}) =>
        capture(event, { ...properties, project_id: card.project_id, $groups: card.analytics_groups })
}

export class CardErrorBoundary extends Component<{ track: Track; children: ReactNode }, { failed: boolean }> {
    state = { failed: false }

    static getDerivedStateFromError(): { failed: boolean } {
        return { failed: true }
    }

    componentDidCatch(error: Error, info: ErrorInfo): void {
        this.props.track('get_started_card_render_error', {
            error_name: error.name,
            error_message: error.message,
            has_component_stack: Boolean(info.componentStack),
        })
    }

    render(): ReactNode {
        if (this.state.failed) {
            return (
                <p className="p-4 text-sm text-muted-foreground">
                    Couldn't show the setup options. The same steps are in the chat.
                </p>
            )
        }
        return this.props.children
    }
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
    const [hasEvents, setHasEvents] = useState(initial.has_events)
    const [copied, setCopied] = useState<CardAction | null>(null)
    const [manualCopy, setManualCopy] = useState<string | null>(null)
    const track = useRef(trackerFor(initial)).current

    useEffect(() => {
        track('get_started_card_rendered', { shell_access: initial.shell_access, has_events: initial.has_events })
    }, [track, initial.shell_access, initial.has_events])

    const onFirstEvent = useCallback(() => {
        setHasEvents(true)
        track('get_started_card_first_event_detected')
        app?.sendMessage({ role: 'user', content: [{ type: 'text', text: FIRST_EVENT_MESSAGE }] }).catch(() => {})
    }, [app, track])

    useFirstEventCheck(app, hasEvents, onFirstEvent)

    const copy = useCallback(
        async (action: CardAction, text: string) => {
            let ok = true
            try {
                await navigator.clipboard.writeText(text)
            } catch {
                ok = false
            }
            setCopied(ok ? action : null)
            setManualCopy(ok ? null : text)
            track('get_started_card_button_clicked', { button: action, copied: ok })
        },
        [track]
    )

    const actions: Record<CardAction, { label: string; detail: string; icon: ReactNode; run: () => void }> = {
        copy_hog_prompt: {
            label: copied === 'copy_hog_prompt' ? 'Copied' : 'Copy setup prompt',
            detail: "Paste it into a coding agent, such as Claude Code, in your app's folder. The agent runs hog setup.",
            icon: copied === 'copy_hog_prompt' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />,
            run: () => void copy('copy_hog_prompt', initial.hog_prompt),
        },
        connect_github: {
            label: 'Connect GitHub',
            detail: 'The setup agent then opens a pull request that adds PostHog to your repository.',
            icon: <ExternalLink className="h-3.5 w-3.5" />,
            run: () => {
                if (initial.github_connect_url) {
                    openLink(initial.github_connect_url)
                }
                track('get_started_card_button_clicked', { button: 'connect_github' })
            },
        },
        copy_snippet: {
            label: copied === 'copy_snippet' ? 'Copied' : 'Copy snippet',
            detail: 'Paste it into the <head> of your site. It includes your project token.',
            icon: copied === 'copy_snippet' ? <Check className="h-3.5 w-3.5" /> : <Copy className="h-3.5 w-3.5" />,
            run: () => void copy('copy_snippet', initial.snippet),
        },
    }

    return (
        <Card className="m-2">
            <CardHeader>
                <CardTitle>Set up PostHog</CardTitle>
                <CardDescription>Project {initial.project_name}</CardDescription>
            </CardHeader>
            <CardContent className="flex flex-col gap-3">
                <FirstEventStatus hasEvents={hasEvents} />
                {hasEvents
                    ? null
                    : cardActions(initial).map((action) => (
                          <div key={action} className="flex flex-col gap-1">
                              <div>
                                  <Button variant="outline" size="sm" onClick={actions[action].run}>
                                      {actions[action].icon}
                                      {actions[action].label}
                                  </Button>
                              </div>
                              <span className="text-xs text-muted-foreground">{actions[action].detail}</span>
                          </div>
                      ))}
                {manualCopy ? (
                    <div className="flex flex-col gap-1">
                        <span className="text-xs text-muted-foreground">
                            The browser blocked copying. Select the text below and copy it.
                        </span>
                        <textarea
                            readOnly
                            value={manualCopy}
                            onFocus={(event) => event.currentTarget.select()}
                            className="h-24 w-full rounded border p-2 font-mono text-xs"
                        />
                    </div>
                ) : null}
            </CardContent>
        </Card>
    )
}

function FirstEventStatus({ hasEvents }: { hasEvents: boolean }): JSX.Element {
    if (hasEvents) {
        return (
            <div className="flex items-center gap-2 text-sm text-success-foreground">
                <Check className="h-4 w-4" />
                <span>PostHog received the first event.</span>
            </div>
        )
    }
    return (
        <div className="flex items-center gap-2 text-sm text-muted-foreground">
            <Spinner />
            <span>Waiting for the first event</span>
        </div>
    )
}

// Checks one call at a time, so a slow answer never overlaps the next check.
function useFirstEventCheck(app: App | null, hasEvents: boolean, onFirstEvent: () => void): void {
    const onFirstEventRef = useRef(onFirstEvent)
    onFirstEventRef.current = onFirstEvent

    useEffect(() => {
        if (!app || hasEvents) {
            return
        }
        const startedAt = Date.now()
        let timer: ReturnType<typeof setTimeout> | undefined
        let stopped = false

        const check = async (): Promise<void> => {
            if (stopped || Date.now() - startedAt > FIRST_EVENT_POLL_LIMIT_MS) {
                return
            }
            if (document.visibilityState !== 'hidden') {
                try {
                    const result = await app.callServerTool({ name: 'get-started', arguments: {} })
                    if (!stopped && readHasEvents(result) === true) {
                        stopped = true
                        onFirstEventRef.current()
                        return
                    }
                } catch {
                    // The host cannot call tools from an app, so the check stops and the card keeps its actions.
                    return
                }
            }
            if (!stopped) {
                timer = setTimeout(() => void check(), FIRST_EVENT_POLL_INTERVAL_MS)
            }
        }

        timer = setTimeout(() => void check(), FIRST_EVENT_POLL_INTERVAL_MS)
        return () => {
            stopped = true
            clearTimeout(timer)
        }
    }, [app, hasEvents])
}
