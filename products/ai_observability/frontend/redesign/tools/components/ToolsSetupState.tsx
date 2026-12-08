import { dayjs } from 'lib/dayjs'
import { LemonTable } from 'lib/lemon-ui/LemonTable'

import { ToolFailureStateApi, type ToolListItemApi, TraceMetricChangeToneApi } from '../../../generated/api.schemas'
import type { CellLoads } from '../../shared/cellLoads'
import { SetupState } from '../../shared/components/SetupState'
import { toolsTableColumns } from './ToolsTableColumns'

const TOOLS_DOCS_URL = 'https://posthog.com/docs/ai-observability/tools'

export interface ToolsSetupStateProps {
    tracesHref: string
    'data-attr': string
}

function exampleTool(
    key: string,
    calls: number,
    failures: number,
    hoursAgo: number,
    series: number[]
): ToolListItemApi {
    return {
        key,
        name: key,
        calls,
        changeLabel: null,
        changeTone: TraceMetricChangeToneApi.Neutral,
        traces: Math.round(calls * 0.7),
        failureRate: failures / calls,
        failures,
        failureState: ToolFailureStateApi.Captured,
        isFailing: false,
        onlyToolShare: 0.1,
        lastSeen: dayjs().subtract(hoursAgo, 'hour').toISOString(),
        series,
    }
}

function exampleTools(): ToolListItemApi[] {
    return [
        exampleTool('search_files', 1240, 12, 1, [180, 200, 210, 190, 230, 230]),
        exampleTool('restore_from_trash', 860, 4, 2, [120, 140, 150, 130, 160, 160]),
        exampleTool('share_folder', 310, 9, 4, [40, 50, 55, 45, 60, 60]),
        exampleTool('check_storage', 95, 1, 7, [12, 15, 18, 14, 18, 18]),
    ]
}

function exampleTraceShares(tools: ToolListItemApi[]): CellLoads<number> {
    return new Map(tools.map((tool) => [tool.key, { status: 'ready', value: 0.4 }]))
}

export function ToolsSetupState({ tracesHref, 'data-attr': dataAttr }: ToolsSetupStateProps): JSX.Element {
    const tools = exampleTools()
    const columns = toolsTableColumns({
        maxCalls: Math.max(...tools.map((tool) => tool.calls)),
        order: null,
        onOrder: () => {},
        onOpen: () => {},
        traceShares: exampleTraceShares(tools),
        lastBucketPartial: false,
        'data-attr': `${dataAttr}-setup-example`,
    })
    return (
        <SetupState
            title="See which tools your AI calls"
            description="Your tools show here once your generations call them. PostHog's SDK wrappers record the tools a model calls for you. Failures show once your app sends the tool results back to the model."
            primaryAction={{
                label: 'Read the docs',
                to: TOOLS_DOCS_URL,
                targetBlank: true,
                'data-attr': `${dataAttr}-setup-docs`,
            }}
            secondaryAction={{
                label: 'View traces instead',
                to: tracesHref,
                'data-attr': `${dataAttr}-setup-traces`,
            }}
            example={<LemonTable columns={columns} dataSource={tools} rowKey="key" size="small" />}
        />
    )
}
