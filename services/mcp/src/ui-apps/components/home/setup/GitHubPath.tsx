import { ExternalLink } from 'lucide-react'
import { useCallback, useEffect, useRef, useState } from 'react'

import { Button, Card, CardContent, CardDescription, CardHeader, CardTitle, Text } from '@posthog/quill'

import type { HomeGitHub } from '../../../apps/home-data'
import { type HomeTrack, trackAction } from '../track'
import { type ChatProjectCheck, readGitHubConnection, type StartedRun } from './github-path'
import { LinkButton } from './LinkButton'
import type { OpenLink } from './open-link'
import type { PostHogToolCaller } from './posthog-tools'
import { RepositoryPicker } from './RepositoryPicker'
import { SetupAgentRun } from './SetupAgentRun'

const MIN_AUTOMATIC_REREAD_GAP_MS = 3_000

type ConnectState = 'idle' | 'opened' | 'refused'

type RereadState = 'idle' | 'checking' | 'still_not_connected' | 'failed'

export function GitHubPath({
    initial,
    caller,
    checkProject,
    projectName,
    integrationsUrl,
    openLink,
    track,
}: {
    initial: HomeGitHub
    caller: PostHogToolCaller | null
    checkProject: () => Promise<ChatProjectCheck>
    projectName: string
    integrationsUrl: string
    openLink: OpenLink
    track: HomeTrack
}): JSX.Element | null {
    const [github, setGithub] = useState(initial)
    const [connect, setConnect] = useState<ConnectState>('idle')
    const [reread, setReread] = useState<RereadState>('idle')
    const [run, setRun] = useState<StartedRun | null>(null)
    const [lastRepository, setLastRepository] = useState<string | null>(null)
    const rereading = useRef(false)
    const lastRereadAt = useRef(0)
    const mounted = useRef(true)

    useEffect(() => {
        mounted.current = true
        return () => {
            mounted.current = false
        }
    }, [])

    useEffect(() => setGithub(initial), [initial])

    const rereadConnection = useCallback(
        async (manual: boolean): Promise<void> => {
            if (!caller || rereading.current) {
                return
            }
            if (!manual && Date.now() - lastRereadAt.current < MIN_AUTOMATIC_REREAD_GAP_MS) {
                return
            }
            rereading.current = true
            lastRereadAt.current = Date.now()
            setReread('checking')
            const connection = await readGitHubConnection(caller)
            rereading.current = false
            if (!mounted.current) {
                return
            }
            if (connection === 'connected') {
                setGithub({ state: 'connected' })
            }
            const next: RereadState =
                connection === 'connected' ? 'idle' : connection === 'not_connected' ? 'still_not_connected' : 'failed'
            setReread(manual || next === 'idle' ? next : 'idle')
        },
        [caller]
    )

    useEffect(() => {
        if (connect === 'idle' || github.state !== 'not_connected') {
            return
        }
        const onReturn = (): void => {
            if (document.visibilityState === 'visible') {
                void rereadConnection(false)
            }
        }
        window.addEventListener('focus', onReturn)
        document.addEventListener('visibilitychange', onReturn)
        return () => {
            window.removeEventListener('focus', onReturn)
            document.removeEventListener('visibilitychange', onReturn)
        }
    }, [connect, github.state, rereadConnection])

    if (github.state === 'unavailable') {
        return null
    }

    return (
        <Card>
            <CardHeader>
                <CardTitle>
                    <h3>Add PostHog with a pull request</h3>
                </CardTitle>
                <CardDescription>
                    PostHog's setup agent adds PostHog to a GitHub repository and opens a pull request for you to review
                    and merge.
                </CardDescription>
            </CardHeader>
            <CardContent className="flex flex-col gap-3">
                {github.state === 'not_connected' ? (
                    <>
                        <div className="flex flex-wrap items-center gap-2">
                            <LinkButton
                                url={github.connect_url}
                                openLink={openLink}
                                variant={connect === 'idle' ? 'primary' : 'outline'}
                                onOpen={() => {
                                    setConnect('opened')
                                    trackAction(track, 'connect_github', { opened: true })
                                }}
                                onRefuse={() => {
                                    setConnect('refused')
                                    trackAction(track, 'connect_github', { opened: false })
                                }}
                            >
                                Connect GitHub
                                <ExternalLink />
                            </LinkButton>
                            {connect !== 'idle' && caller ? (
                                <Button
                                    variant="primary"
                                    loading={reread === 'checking'}
                                    onClick={() => void rereadConnection(true)}
                                >
                                    I've connected it
                                </Button>
                            ) : null}
                        </div>
                        <ConnectionNote connect={connect} canReread={caller !== null} reread={reread} />
                    </>
                ) : run ? (
                    <SetupAgentRun
                        run={run}
                        caller={caller}
                        openLink={openLink}
                        track={track}
                        onRestart={() => setRun(null)}
                    />
                ) : (
                    <RepositoryPicker
                        caller={caller}
                        checkProject={checkProject}
                        projectName={projectName}
                        integrationsUrl={integrationsUrl}
                        openLink={openLink}
                        track={track}
                        initialRepository={lastRepository}
                        onStarted={(started) => {
                            setLastRepository(started.repository)
                            setRun(started)
                        }}
                    />
                )}
            </CardContent>
        </Card>
    )
}

function ConnectionNote({
    connect,
    canReread,
    reread,
}: {
    connect: ConnectState
    canReread: boolean
    reread: RereadState
}): JSX.Element | null {
    if (connect === 'idle') {
        return null
    }
    const note = !canReread
        ? 'After you connect GitHub, ask in the chat to start the setup agent on your repository.'
        : reread === 'still_not_connected'
          ? "GitHub isn't connected to this project yet. Finish connecting GitHub, then try again."
          : reread === 'failed'
            ? "Couldn't check the GitHub connection. Try again."
            : connect === 'opened'
              ? 'Finish connecting in the page that opened, then come back here.'
              : 'After you connect GitHub with the link, come back here.'
    return (
        <Text size="sm" variant="muted" role="status">
            {note}
        </Text>
    )
}
