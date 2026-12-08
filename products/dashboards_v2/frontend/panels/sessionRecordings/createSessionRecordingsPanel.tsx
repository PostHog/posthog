import { lazyWithRetry } from 'lib/utils/retryImport'

import { NodeKind } from '~/queries/schema/schema-general'

import type { MenuAction } from '../../menu/menuAction'
import type { RunQuery } from '../../query/queryTypes'
import { type PanelType, definePanel } from '../core/panelDefinition'
import type { ContentPanel } from '../core/panelSchema'
import { PanelMessage } from '../core/PanelView'
import { SessionRecordingsLoading } from './SessionRecordingsLoading'
import type { UseRecordingScopeOptions } from './SessionRecordingsPanel'
import {
    DEFAULT_DATE_FROM,
    DEFAULT_LIMIT,
    DEFAULT_ORDER,
    RECORDINGS_ORDERS,
    type RecordingsOrder,
    type SessionRecordingsConfig,
    recordingsLimit,
    sessionRecordingsSpec,
} from './sessionRecordingsSpec'

const SessionRecordingsPanel = lazyWithRetry(() =>
    import('./SessionRecordingsPanel').then((module) => ({ default: module.SessionRecordingsPanel }))
)

const ORDER_LABELS: Record<RecordingsOrder, string> = {
    start_time: 'Latest',
    activity_score: 'Most active',
    duration: 'Longest',
    console_error_count: 'Most console errors',
}

/**
 * A list of session recordings. Its `RecordingsQuery` runs through the host's `runQuery`, as a chart's query does, and
 * `openRecording` plays one. Without a runner, or with `sampleData`, it draws made-up recordings and runs nothing.
 */
export function createSessionRecordingsPanel({
    runQuery,
    openRecording,
    sampleData = false,
    canView = true,
    useScopeOptions,
}: {
    runQuery?: RunQuery
    openRecording?: (id: string) => void
    sampleData?: boolean
    /** False when the person has no access to session replay: tiles say so, and none can be added. */
    canView?: boolean
    /** A hook that returns the collections and saved filters a tile can be narrowed to. */
    useScopeOptions?: UseRecordingScopeOptions
} = {}): PanelType {
    function Recordings({
        panel,
        setConfig,
    }: {
        panel: ContentPanel<SessionRecordingsConfig>
        setConfig?: (config: SessionRecordingsConfig) => void
    }): JSX.Element {
        if (!canView) {
            return (
                <PanelMessage
                    problem="error"
                    title="No access to session replay"
                    description="Ask an admin for access to session replay to see these recordings."
                />
            )
        }
        return (
            <SessionRecordingsPanel
                config={panel.config}
                runQuery={sampleData ? undefined : runQuery}
                openRecording={openRecording}
                setConfig={setConfig}
                useScopeOptions={useScopeOptions}
            />
        )
    }
    function Loading({ panel }: { panel: ContentPanel<SessionRecordingsConfig> }): JSX.Element {
        return <SessionRecordingsLoading rows={recordingsLimit(panel.config.query.limit)} />
    }
    return definePanel<SessionRecordingsConfig, 'session_recordings'>({
        ...sessionRecordingsSpec,
        addTileOptions: canView
            ? [
                  {
                      label: 'Session recordings',
                      group: 'PostHog products',
                      create: () => ({
                          type: 'session_recordings',
                          title: 'Recent recordings',
                          config: {
                              query: {
                                  kind: NodeKind.RecordingsQuery,
                                  order: DEFAULT_ORDER,
                                  limit: DEFAULT_LIMIT,
                                  date_from: DEFAULT_DATE_FROM,
                              },
                          },
                      }),
                  },
              ]
            : [],
        Component: Recordings,
        Loading,
        menuActions: (actions, { panel, setConfig, disabledReason: editDisabledReason }): MenuAction[] => {
            const disabledReason = canView ? editDisabledReason : 'You need access to session replay to change this'
            return [
                ...actions,
                {
                    key: 'recordings-order',
                    label: 'Sort by',
                    dataAttr: 'dashboard-v2-recordings-order',
                    disabledReason,
                    group: 'panel',
                    choice: true,
                    submenu: RECORDINGS_ORDERS.map((orderBy) => ({
                        key: `recordings-order-${orderBy}`,
                        label: ORDER_LABELS[orderBy],
                        dataAttr: `dashboard-v2-recordings-order-${orderBy}`,
                        disabledReason,
                        checked: (panel.config.query.order ?? DEFAULT_ORDER) === orderBy,
                        onSelect: () =>
                            setConfig({ ...panel.config, query: { ...panel.config.query, order: orderBy } }),
                    })),
                },
            ]
        },
    })
}
