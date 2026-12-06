import type { App } from '@modelcontextprotocol/ext-apps'
import { useCallback, useId, useMemo, useState } from 'react'

import { Heading, Text } from '@posthog/quill'

import { installPrompt } from '../../../../lib/setup-prompt'
import { checksFirstEvent, type CheckStopReason } from '../../../apps/get-started-card'
import type { HomeData, HomeSetup } from '../../../apps/home-data'
import { type HomeTrack, homeTracker, trackAction } from '../track'
import { ByHandPath } from './ByHandPath'
import { CodingAgentPath } from './CodingAgentPath'
import { DataSourcePath } from './DataSourcePath'
import { type FirstEventCheck, FirstEventStatus } from './FirstEventStatus'
import { type ChatProjectCheck, checkChatProject } from './github-path'
import { GitHubPath } from './GitHubPath'
import { hostLinkOpener, type OpenLink } from './open-link'
import { type PostHogToolCaller, postHogToolCaller } from './posthog-tools'
import { type SetupPath, setupPaths } from './setup-paths'
import { SiteBuildersPath } from './SiteBuildersPath'
import { useFirstEventCheck } from './useFirstEventCheck'

export interface SetupPathsProps {
    data: HomeData
    app: App | null
    openLink: (url: string) => void
    onFirstEvent: (data: HomeData | null) => void
}

function initialCheck(data: HomeData, app: App | null): FirstEventCheck {
    if (!app?.getHostCapabilities()?.serverTools) {
        return { state: 'stopped', reason: 'unsupported' }
    }
    return checksFirstEvent({ has_events: data.has_events === true, issued_at: data.issued_at }, Date.now())
        ? { state: 'checking' }
        : { state: 'stopped', reason: 'time_limit' }
}

export function SetupPaths({ data, app, openLink, onFirstEvent }: SetupPathsProps): JSX.Element {
    const headingId = useId()
    const [track] = useState(() => homeTracker(data))
    const [startingCheck] = useState(() => initialCheck(data, app))
    const [check, setCheck] = useState(startingCheck)
    const [issuedAt] = useState(() => Date.parse(data.issued_at))
    const projectId = data.project_id
    const conversationId = data.conversation_id
    const caller = useMemo(
        () => (app?.getHostCapabilities()?.serverTools ? postHogToolCaller(app, conversationId) : null),
        [app, conversationId]
    )
    const openPage = useMemo(() => hostLinkOpener(app, openLink), [app, openLink])
    const checkProject = useCallback(
        async (): Promise<ChatProjectCheck> =>
            app ? checkChatProject(app, projectId, conversationId) : { state: 'unknown' },
        [app, projectId, conversationId]
    )

    const handleFirstEvent = useCallback(
        (afterWaiting: boolean, home: HomeData | null) => {
            setCheck({ state: 'received' })
            track('mcp_ui_app_home_first_event_detected', { after_waiting: afterWaiting })
            if (app?.getHostCapabilities()?.updateModelContext) {
                app.updateModelContext({
                    content: [
                        {
                            type: 'text',
                            text: `PostHog project ${projectId} received its first event, so event queries can return rows.`,
                        },
                    ],
                }).catch(() => {})
            }
            onFirstEvent(home)
        },
        [app, track, projectId, onFirstEvent]
    )

    const handleStop = useCallback(
        (reason: CheckStopReason) => {
            setCheck({ state: 'stopped', reason })
            track('mcp_ui_app_home_check_stopped', { reason })
        },
        [track]
    )

    const restartChecks = useFirstEventCheck({
        app,
        projectId,
        conversationId,
        issuedAt,
        initialCheck: startingCheck,
        onFirstEvent: handleFirstEvent,
        onStop: handleStop,
    })

    const checkAgain = (): void => {
        setCheck({ state: 'checking' })
        restartChecks()
        trackAction(track, 'check_again', { check: 'first_event' })
    }

    return (
        <section aria-labelledby={headingId} className="flex flex-col gap-4">
            <div className="flex flex-col gap-1">
                <Heading id={headingId}>Set up PostHog</Heading>
                <Text size="sm" variant="muted">
                    No events have reached this project yet. Choose a way to send the first one.
                </Text>
            </div>
            <FirstEventStatus check={check} onCheckAgain={checkAgain} />
            {check.state === 'received' ? null : data.setup ? (
                <SetupOptions
                    setup={data.setup}
                    projectName={data.project_name}
                    integrationsUrl={`${data._posthogUrl}/settings/environment-integrations`}
                    app={app}
                    caller={caller}
                    checkProject={checkProject}
                    openLink={openPage}
                    track={track}
                />
            ) : (
                <Text size="sm" variant="muted">
                    Couldn't load the setup options. Ask in the chat to set up PostHog.
                </Text>
            )}
        </section>
    )
}

function SetupOptions({
    setup,
    projectName,
    integrationsUrl,
    app,
    caller,
    checkProject,
    openLink,
    track,
}: {
    setup: HomeSetup
    projectName: string
    integrationsUrl: string
    app: App | null
    caller: PostHogToolCaller | null
    checkProject: () => Promise<ChatProjectCheck>
    openLink: OpenLink
    track: HomeTrack
}): JSX.Element {
    const card = (path: Exclude<SetupPath, 'by_hand'>): JSX.Element => {
        switch (path) {
            case 'github':
                return (
                    <GitHubPath
                        initial={setup.github}
                        caller={caller}
                        checkProject={checkProject}
                        projectName={projectName}
                        integrationsUrl={integrationsUrl}
                        openLink={openLink}
                        track={track}
                    />
                )
            case 'coding_agent':
                return (
                    <CodingAgentPath
                        prompt={installPrompt(setup.cloud)}
                        shellAccess={setup.shell_access}
                        app={app}
                        track={track}
                    />
                )
            case 'site_builder':
                return <SiteBuildersPath snippet={setup.snippet} openLink={openLink} track={track} />
            case 'data_source':
                return <DataSourcePath url={setup.data_source_url} openLink={openLink} track={track} />
        }
    }
    const cards = setupPaths(setup).filter((path): path is Exclude<SetupPath, 'by_hand'> => path !== 'by_hand')

    return (
        <>
            <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2">
                {cards.map((path, index) => (
                    <div key={path} className={index === 0 ? 'grid @3xl:col-span-2' : 'grid'}>
                        {card(path)}
                    </div>
                ))}
            </div>
            <ByHandPath snippet={setup.snippet} track={track} />
        </>
    )
}
