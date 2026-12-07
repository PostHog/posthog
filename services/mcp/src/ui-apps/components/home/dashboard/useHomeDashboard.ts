import { useCallback, useEffect, useRef, useState } from 'react'

import type { HomeDashboard, HomeDashboardRef, HomeTile } from '../../../apps/home-data'
import { callHomeData, type HomeDataCaller } from '../home-data-client'
import { createTileLoader, type TileAnswer, type TileLoad, type TileLoader } from './tile-loader'

export type HomeDashboardInfo = NonNullable<HomeDashboard['dashboard']>

export interface DashboardTileView {
    tile: HomeTile
    // Null for text tiles, which have nothing to load.
    load: TileLoad | null
}

export interface HomeDashboardState {
    state: 'loading' | 'ready' | 'error' | 'unsupported'
    // Null while loading, and when the project has no dashboard to show.
    dashboard: HomeDashboardInfo | null
    // The dashboard a switch is loading, so the header can name it before it arrives.
    switchingTo: HomeDashboardRef | null
    tiles: DashboardTileView[]
    moreTiles: number
    dashboards: HomeDashboardRef[]
    switchDashboard: (dashboardId: number) => void
    retry: () => void
    refreshInBackground: () => void
    retryTile: (insightId: number) => void
    refreshTile: (insightId: number) => void
}

type DashboardLoad = { state: 'loading' } | { state: 'error' } | { state: 'ready'; data: HomeDashboard }

const NO_LOADS: ReadonlyMap<number, TileLoad> = new Map()

export function useHomeDashboard(app: HomeDataCaller | null, projectId: number): HomeDashboardState {
    const [dashboards, setDashboards] = useState<HomeDashboardRef[]>([])
    const [picked, setPicked] = useState<{ projectId: number; dashboardId: number } | null>(null)
    const [load, setLoad] = useState<DashboardLoad>({ state: 'loading' })
    const [tileLoads, setTileLoads] = useState<ReadonlyMap<number, TileLoad>>(NO_LOADS)
    const [attempt, setAttempt] = useState(0)
    const [unsupported, setUnsupported] = useState(false)
    const loaderRef = useRef<TileLoader | null>(null)
    const backgroundRef = useRef(false)

    const dashboardId = picked?.projectId === projectId ? picked.dashboardId : null

    useEffect(() => {
        setDashboards([])
    }, [projectId])

    useEffect(() => {
        if (!app || unsupported) {
            return
        }
        const controller = new AbortController()
        void callHomeData(app, { part: 'dashboards', project_id: projectId }, controller.signal).then((answer) => {
            if (controller.signal.aborted) {
                return
            }
            if (answer.state === 'ready') {
                setDashboards(answer.dashboards)
            } else if (answer.unsupported) {
                setUnsupported(true)
            }
        })
        return () => controller.abort()
    }, [app, projectId, attempt, unsupported])

    useEffect(() => {
        if (!app || unsupported) {
            return
        }
        const controller = new AbortController()
        // A background reload keeps the current dashboard on screen, even when it fails.
        const background = backgroundRef.current
        backgroundRef.current = false
        if (!background) {
            setLoad({ state: 'loading' })
        }
        void callHomeData(
            app,
            { part: 'dashboard', project_id: projectId, dashboard_id: dashboardId },
            controller.signal
        ).then((answer) => {
            if (controller.signal.aborted) {
                return
            }
            if (answer.state === 'ready') {
                setLoad({ state: 'ready', data: answer })
            } else if (answer.unsupported) {
                setUnsupported(true)
            } else if (!background) {
                setLoad({ state: 'error' })
            }
        })
        return () => controller.abort()
    }, [app, projectId, dashboardId, attempt, unsupported])

    const data = load.state === 'ready' ? load.data : null

    useEffect(() => {
        const shown = data?.dashboard
        if (!app || !data || !shown) {
            setTileLoads(NO_LOADS)
            return
        }
        const loader = createTileLoader({
            tiles: data.tiles,
            call: async (job, signal): Promise<TileAnswer> => {
                const tile = await callHomeData(
                    app,
                    {
                        part: 'tile',
                        project_id: projectId,
                        dashboard_id: shown.id,
                        insight_id: job.insightId,
                        mode: job.mode,
                        query_id: job.queryId,
                        refreshed_after: job.refreshedAfter,
                    },
                    signal
                )
                if (tile.state !== 'error') {
                    return tile.result
                }
                if (tile.unsupported) {
                    setUnsupported(true)
                }
                return { status: 'failed', message: tile.message }
            },
            onChange: setTileLoads,
        })
        loaderRef.current = loader
        loader.start()
        return () => {
            loader.dispose()
            loaderRef.current = null
        }
    }, [app, projectId, data])

    const switchDashboard = useCallback((nextId: number) => setPicked({ projectId, dashboardId: nextId }), [projectId])
    const retry = useCallback(() => setAttempt((value) => value + 1), [])
    const refreshInBackground = useCallback(() => {
        backgroundRef.current = true
        setAttempt((value) => value + 1)
    }, [])
    const retryTile = useCallback((insightId: number) => loaderRef.current?.retry(insightId), [])
    const refreshTile = useCallback((insightId: number) => loaderRef.current?.refresh(insightId), [])

    const tiles = (data?.dashboard ? data.tiles : []).map((tile) => ({
        tile,
        load: tile.kind === 'insight' && tile.insight_id !== null ? (tileLoads.get(tile.insight_id) ?? null) : null,
    }))

    return {
        state: unsupported ? 'unsupported' : load.state,
        dashboard: data?.dashboard ?? null,
        switchingTo:
            load.state === 'loading' && dashboardId !== null
                ? (dashboards.find((dashboard) => dashboard.id === dashboardId) ?? null)
                : null,
        tiles,
        moreTiles: data?.more_tiles ?? 0,
        dashboards,
        switchDashboard,
        retry,
        refreshInBackground,
        retryTile,
        refreshTile,
    }
}
