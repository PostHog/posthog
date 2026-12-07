import type { App } from '@modelcontextprotocol/ext-apps'
import { useCallback, useId, useMemo, useRef, useState } from 'react'

import * as mailboxHoggie from '@posthog/brand/hoggies/png/mailbox'
import { Collapsible, CollapsibleContent, CollapsibleTrigger, Heading, Text } from '@posthog/quill'

import { installPrompt } from '../../../../lib/setup-prompt'
import {
    type CheckAnswer,
    checksFirstEvent,
    type CheckStopReason,
    type FirstEventCheck,
} from '../../../apps/get-started-card'
import type { HomeData, HomeSetup } from '../../../apps/home-data'
import { useFirstEventWatch } from '../../../hooks/useFirstEventWatch'
import { FirstEventStatus } from '../../FirstEventStatus'
import { Hoggie } from '../Hoggie'
import { loadHome } from '../home-data-client'
import { type HomeTrack, homeTracker, trackAction } from '../track'
import { ByHandPath } from './ByHandPath'
import { CodingAgentPath } from './CodingAgentPath'
import { DataSourcePath } from './DataSourcePath'
import { type ChatProjectCheck, checkChatProject } from './github-path'
import { GitHubPath } from './GitHubPath'
import { hostLinkOpener, type OpenLink } from './open-link'
import { postHogToolCaller } from './posthog-tools'
import { firstEventAnswer, type SetupPath, setupLayout } from './setup-paths'
import { SiteBuildersPath } from './SiteBuildersPath'

const FIRST_EVENT_CHECK_TIMEOUT_MS = 15_000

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
    const latestHome = useRef<HomeData | null>(null)
    const projectId = data.project_id
    const conversationId = data.conversation_id
    const openPage = useMemo(() => hostLinkOpener(app, openLink), [app, openLink])
    const checkProject = useCallback(
        async (): Promise<ChatProjectCheck> =>
            app ? checkChatProject(app, projectId, conversationId) : { state: 'unknown' },
        [app, projectId, conversationId]
    )

    const checkForFirstEvent = useMemo(
        () =>
            app
                ? async (): Promise<CheckAnswer> => {
                      const home = await loadHome(app, projectId, conversationId, FIRST_EVENT_CHECK_TIMEOUT_MS)
                      latestHome.current = home.state === 'loaded' ? home.data : null
                      return firstEventAnswer(home)
                  }
                : null,
        [app, projectId, conversationId]
    )

    const handleFirstEvent = useCallback(
        (afterWaiting: boolean) => {
            setCheck({ state: 'received' })
            track('mcp_ui_app_home_first_event_detected', { after_waiting: afterWaiting })
            onFirstEvent(latestHome.current)
        },
        [track, onFirstEvent]
    )

    const handleStop = useCallback(
        (reason: CheckStopReason) => {
            setCheck({ state: 'stopped', reason })
            track('mcp_ui_app_home_check_stopped', { reason })
        },
        [track]
    )

    const restartChecks = useFirstEventWatch({
        check: checkForFirstEvent,
        projectId,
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
            <div className="flex items-center justify-between gap-6">
                <div className="flex min-w-0 flex-col gap-2">
                    <Heading id={headingId}>Set up PostHog</Heading>
                    <FirstEventStatus
                        check={check}
                        askToCheck="Ask in the chat whether PostHog received the first event."
                        onCheckAgain={checkAgain}
                    />
                </div>
                <Hoggie image={mailboxHoggie} className="hidden h-20 shrink-0 @lg:block" />
            </div>
            {check.state === 'received' ? null : data.setup ? (
                <SetupOptions
                    setup={data.setup}
                    projectName={data.project_name}
                    integrationsUrl={`${data._posthogUrl}/settings/environment-integrations`}
                    app={app}
                    conversationId={conversationId}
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
    conversationId,
    checkProject,
    openLink,
    track,
}: {
    setup: HomeSetup
    projectName: string
    integrationsUrl: string
    app: App | null
    conversationId: string | null
    checkProject: () => Promise<ChatProjectCheck>
    openLink: OpenLink
    track: HomeTrack
}): JSX.Element {
    const { read, write } = setup.exec_tools
    const caller = useMemo(
        () =>
            app?.getHostCapabilities()?.serverTools ? postHogToolCaller(app, { read, write }, conversationId) : null,
        [app, read, write, conversationId]
    )
    const card = (path: SetupPath): JSX.Element => {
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
                return <SiteBuildersPath openLink={openLink} track={track} />
            case 'data_source':
                return <DataSourcePath url={setup.data_source_url} openLink={openLink} track={track} />
        }
    }
    const { lead, others } = setupLayout(setup)
    const otherPaths = (
        <>
            <PathGrid paths={others} card={card} />
            <ByHandPath snippet={setup.snippet} track={track} />
        </>
    )
    if (!lead) {
        return otherPaths
    }

    return (
        <>
            {card(lead)}
            <Collapsible
                onOpenChange={(open) => {
                    if (open) {
                        trackAction(track, 'show_other_setup_paths', { lead })
                    }
                }}
            >
                <CollapsibleTrigger>Other ways to set up</CollapsibleTrigger>
                <CollapsibleContent>
                    <div className="flex flex-col gap-4 pt-2">{otherPaths}</div>
                </CollapsibleContent>
            </Collapsible>
        </>
    )
}

function PathGrid({ paths, card }: { paths: SetupPath[]; card: (path: SetupPath) => JSX.Element }): JSX.Element {
    return (
        <div className="grid grid-cols-1 gap-4 @3xl:grid-cols-2">
            {paths.map((path, index) => (
                <div key={path} className={takesWholeRow(index, paths.length) ? 'grid @3xl:col-span-2' : 'grid'}>
                    {card(path)}
                </div>
            ))}
        </div>
    )
}

function takesWholeRow(index: number, count: number): boolean {
    return index === 0 && count % 2 === 1
}
