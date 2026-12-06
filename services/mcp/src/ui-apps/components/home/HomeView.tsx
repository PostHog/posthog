import type { App } from '@modelcontextprotocol/ext-apps'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
    type HomeBriefingDays,
    type HomeData,
    type HomeProjectRef,
    type HomeResult,
    homeCall,
} from '../../apps/home-data'
import { parseToolResultContent } from '../../hooks/useToolResult'
import { FirstEventBanner } from './FirstEventBanner'
import {
    askStatus,
    briefMeMessage,
    type HomeAnswer,
    type HomeRefresh,
    type HomeRetry,
    readHomeAnswer,
} from './home-view'
import { type HomeAsk, HomeDataState } from './HomeDataState'
import { HomeHeader, type HomeRefreshState } from './HomeHeader'
import { HomeUnavailable } from './HomeUnavailable'
import { homeModelContext, useHomeModelContext } from './model-context'
import { OtherProjectHint, type OtherProjectLoad } from './OtherProjectHint'
import { SetupPaths } from './setup/SetupPaths'
import { homeTracker, trackAction } from './track'
import { useAskInChat } from './useAskInChat'
import { useHomeSections } from './useHomeSections'

async function askHome(app: App, projectId: number, conversationId: string | null): Promise<HomeAnswer> {
    try {
        const result = await app.callServerTool(homeCall(projectId, conversationId))
        return {
            data: parseToolResultContent<HomeResult>(result.structuredContent, result._meta),
            isError: result.isError,
        }
    } catch (error) {
        return { error }
    }
}

function refreshAfter(outcome: HomeRefresh): HomeRefreshState {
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
    const [firstEvent, setFirstEvent] = useState(false)
    const [days, setDays] = useState<HomeBriefingDays>(7)
    const track = useMemo(() => homeTracker(data), [data])
    const chat = useAskInChat(app)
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
        track('mcp_ui_app_home_viewed', {
            state: data.has_events === false ? 'setup' : 'data',
            insight_count: data.insights.length,
        })
    }, [track, data])

    const load = useCallback(
        async (target: number): Promise<HomeRefresh | null> => {
            if (!app) {
                return null
            }
            const request = ++latestRequest.current
            setRefresh('refreshing')
            const outcome = readHomeAnswer(await askHome(app, target, conversationId))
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
            setFirstEvent(true)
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

    if (unavailable) {
        return <HomeUnavailable openLink={openLink} />
    }

    const retry: HomeRetry | null =
        refresh === 'unsupported' ? null : { retrying: refresh === 'refreshing', onRetry: () => void refetch() }
    const otherProject = data.other_project

    const ask: HomeAsk = (target, text, action, properties = {}) => {
        void chat.ask(target, text).then((sent) => trackAction(track, action, { ...properties, via: chat.mode, sent }))
    }

    const refreshAll = (): void => {
        trackAction(track, 'refresh', { via: 'header' })
        void refetch()
        if (!settingUp) {
            sections.briefing.retry()
            sections.dashboard.retry()
        }
    }

    return (
        <div className="@container mx-auto flex w-full max-w-6xl flex-col gap-6 px-6 py-6">
            <HomeHeader
                projectName={data.project_name}
                posthogUrl={data._posthogUrl}
                live={!settingUp && sections.feed.status === 'live'}
                period={
                    settingUp || !canCallTools || sections.briefing.unsupported
                        ? null
                        : {
                              days,
                              onChange: (next) => {
                                  setDays(next)
                                  trackAction(track, 'change_period', { days: next })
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
                status={chat.outcome ? askStatus(chat.mode, chat.outcome.sent) : null}
                refresh={refresh}
                onRefresh={refreshAll}
                openLink={openLink}
            />
            {firstEvent ? (
                <FirstEventBanner
                    projectId={projectId}
                    app={app}
                    track={track}
                    onDismiss={() => setFirstEvent(false)}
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
