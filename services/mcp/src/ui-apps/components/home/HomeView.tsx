import type { App } from '@modelcontextprotocol/ext-apps'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import type { HomeBriefingDays, HomeData, HomeProjectRef } from '../../apps/home-data'
import { FirstEventBanner } from './FirstEventBanner'
import { type HomeLoad, loadHome } from './home-data-client'
import { askStatus, briefMeMessage, type HomeRetry, type HomeStatus } from './home-view'
import { type HomeAsk, HomeDataState } from './HomeDataState'
import { HomeHeader, type HomeRefreshState } from './HomeHeader'
import { HomeUnavailable } from './HomeUnavailable'
import { homeModelContext, useHomeModelContext } from './model-context'
import { OtherProjectHint, type OtherProjectLoad } from './OtherProjectHint'
import { setupLayout } from './setup/setup-paths'
import { SetupPaths } from './setup/SetupPaths'
import { homeTracker, trackAction } from './track'
import { useAskInChat } from './useAskInChat'
import { useHedgehogMode } from './useHedgehogMode'
import { useHomeDataChanges } from './useHomeDataChanges'
import { useHomeSections } from './useHomeSections'

const HOME_REFRESH_TIMEOUT_MS = 60_000

function refreshAfter(outcome: HomeLoad): HomeRefreshState {
    return outcome.state === 'failed' || outcome.state === 'unsupported' ? outcome.state : 'idle'
}

export function HomeView({
    initial,
    app,
    openLink,
}: {
    initial: HomeData
    app: App | null
    openLink: (url: string) => void
}): JSX.Element {
    const canCallTools = Boolean(app?.getHostCapabilities()?.serverTools)
    const [data, setData] = useState(initial)
    const [unavailable, setUnavailable] = useState(false)
    const [refresh, setRefresh] = useState<HomeRefreshState>(canCallTools ? 'idle' : 'unsupported')
    const [otherProjectLoad, setOtherProjectLoad] = useState<OtherProjectLoad>('idle')
    const [firstEvent, setFirstEvent] = useState<'none' | 'shown' | 'dismissed'>('none')
    const [days, setDays] = useState<HomeBriefingDays>(7)
    const [hedgehogFailed, setHedgehogFailed] = useState(false)
    const track = useMemo(() => homeTracker(data), [data])
    const chat = useAskInChat(app)
    const hedgehogMode = useHedgehogMode(() =>
        trackAction(track, 'toggle_hedgehog_mode', { enabled: false, via: 'quit' })
    )
    const viewed = useRef(false)
    const latestRequest = useRef(0)
    const conversationId = data.conversation_id
    const projectId = data.project_id
    const settingUp = data.has_events === false
    const sections = useHomeSections(app, projectId, days, canCallTools && !settingUp)

    useHomeModelContext(
        app,
        homeModelContext({
            projectId,
            projectName: data.project_name,
            firstEvent: firstEvent !== 'none',
            briefing: settingUp ? null : sections.briefing.briefing,
            dashboard: settingUp ? null : sections.dashboard.dashboard,
        })
    )

    useEffect(() => {
        setData(initial)
        setUnavailable(false)
    }, [initial])

    useEffect(() => {
        if (viewed.current) {
            return
        }
        viewed.current = true
        const settingUp = data.has_events === false
        track('mcp_ui_app_home_viewed', {
            state: settingUp ? 'setup' : 'data',
            insight_count: data.insights.length,
            setup_lead: settingUp && data.setup ? setupLayout(data.setup).lead : null,
        })
    }, [track, data])

    const load = useCallback(
        async (target: number): Promise<HomeLoad | null> => {
            if (!app) {
                return null
            }
            const request = ++latestRequest.current
            setRefresh('refreshing')
            const outcome = await loadHome(app, target, conversationId, HOME_REFRESH_TIMEOUT_MS)
            if (request !== latestRequest.current) {
                return null
            }
            if (outcome.state === 'loaded') {
                setData(outcome.data)
            } else if (outcome.state === 'unavailable') {
                setUnavailable(true)
            }
            return outcome
        },
        [app, conversationId]
    )

    const refetch = useCallback(async (): Promise<void> => {
        const outcome = await load(projectId)
        if (outcome) {
            setRefresh(refreshAfter(outcome))
        }
    }, [load, projectId])

    const showOtherProject = async (project: HomeProjectRef): Promise<void> => {
        setOtherProjectLoad('loading')
        const outcome = await load(project.id)
        if (!outcome) {
            setOtherProjectLoad('idle')
            return
        }
        // The hint reports its own failure, so the header does not repeat it.
        setRefresh(outcome.state === 'unsupported' ? 'unsupported' : 'idle')
        setOtherProjectLoad(outcome.state === 'failed' || outcome.state === 'unsupported' ? 'failed' : 'idle')
        trackAction(track, 'show_other_project', { loaded: outcome.state === 'loaded' })
    }

    const onFirstEvent = useCallback(
        (next: HomeData | null): void => {
            setFirstEvent('shown')
            if (!next) {
                void refetch()
                return
            }
            latestRequest.current += 1
            setData(next)
            setRefresh((current) => (current === 'unsupported' ? current : 'idle'))
        },
        [refetch]
    )

    useHomeDataChanges(app, projectId, canCallTools && !settingUp, () => {
        sections.dashboard.refreshInBackground()
        void refetch()
    })

    if (unavailable) {
        return <HomeUnavailable openLink={openLink} />
    }

    const retry: HomeRetry | null =
        refresh === 'unsupported' ? null : { retrying: refresh === 'refreshing', onRetry: () => void refetch() }
    const otherProject = data.other_project

    const ask: HomeAsk = (target, text, action, properties = {}) => {
        void chat.ask(target, text).then((delivery) => {
            // The header has one status line, so a newer chat result replaces a hedgehog mode failure.
            setHedgehogFailed(false)
            trackAction(track, action, { ...properties, via: chat.mode, sent: delivery === 'sent', delivery })
        })
    }

    const toggleHedgehogMode = (enabled: boolean): void => {
        setHedgehogFailed(false)
        if (!enabled) {
            hedgehogMode?.turnOff()
            trackAction(track, 'toggle_hedgehog_mode', { enabled, via: 'toggle' })
            return
        }
        void hedgehogMode?.turnOn().then((outcome) => {
            if (outcome.status === 'failed') {
                setHedgehogFailed(true)
            }
            trackAction(track, 'toggle_hedgehog_mode', {
                enabled,
                via: 'toggle',
                outcome: outcome.status,
                error_name: outcome.status === 'failed' ? outcome.errorName : null,
            })
        })
    }

    const status: HomeStatus | null = hedgehogFailed
        ? { text: "Couldn't load hedgehog mode. Try again.", failed: true }
        : chat.outcome
          ? askStatus(chat.mode, chat.outcome.delivery)
          : null

    const refreshAll = (): void => {
        trackAction(track, 'refresh', { via: 'header' })
        void refetch()
        if (!settingUp) {
            sections.briefing.retry()
            sections.dashboard.retry()
        }
    }

    // ChatGPT draws its message box over the bottom of a full-screen app and reports no safe area inset for it, so the
    // page leaves room for the last row to scroll above it. A host that reports the inset gets it from the app wrapper.
    const hostContext = app?.getHostContext()
    const roomForMessageBox = hostContext?.displayMode !== 'inline' && !hostContext?.safeAreaInsets?.bottom

    return (
        <div
            className={`@container mx-auto flex w-full max-w-6xl flex-col gap-6 px-6 pt-6 ${roomForMessageBox ? 'pb-48' : 'pb-6'}`}
        >
            <HomeHeader
                projectName={data.project_name}
                posthogUrl={data._posthogUrl}
                live={!settingUp && sections.feed.status === 'live'}
                period={
                    settingUp || !canCallTools || sections.briefing.unsupported
                        ? null
                        : {
                              days,
                              onChange: (next, source) => {
                                  setDays(next)
                                  trackAction(track, 'change_period', { days: next, custom: source === 'custom' })
                              },
                          }
                }
                briefMe={
                    settingUp
                        ? null
                        : {
                              loading: chat.pending === 'brief_me',
                              onClick: () => ask('brief_me', briefMeMessage(projectId, days), 'brief_me', { days }),
                          }
                }
                status={status}
                refresh={refresh}
                onRefresh={refreshAll}
                hedgehogMode={hedgehogMode && { status: hedgehogMode.status, onChange: toggleHedgehogMode }}
                openLink={openLink}
            />
            {firstEvent === 'shown' ? (
                <FirstEventBanner
                    projectId={projectId}
                    app={app}
                    track={track}
                    onDismiss={() => setFirstEvent('dismissed')}
                />
            ) : null}
            {data.has_events === false ? (
                <>
                    {otherProject ? (
                        <OtherProjectHint
                            project={otherProject}
                            load={otherProjectLoad}
                            onShow={refresh === 'unsupported' ? null : () => void showOtherProject(otherProject)}
                        />
                    ) : null}
                    <SetupPaths key={projectId} data={data} app={app} openLink={openLink} onFirstEvent={onFirstEvent} />
                </>
            ) : (
                <HomeDataState
                    data={data}
                    sections={canCallTools ? sections : null}
                    days={days}
                    chat={chat}
                    ask={ask}
                    openLink={openLink}
                    track={track}
                    retry={retry}
                />
            )}
        </div>
    )
}
