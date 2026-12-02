import type { MetricCatalogContent } from '@/tools/types'

import METRIC_CHANGE_EXAMPLE_EMPTY from 'products/data_catalog/mcp/instructions/metric-change-example-empty.md'
import METRIC_CHANGE_EXAMPLE from 'products/data_catalog/mcp/instructions/metric-change-example.md'
import METRIC_EXAMPLE_CLI_CLAUDE from 'products/data_catalog/mcp/instructions/metric-example-cli-claude.md'
import METRIC_EXAMPLE_CLI_EMPTY from 'products/data_catalog/mcp/instructions/metric-example-cli-empty.md'
import METRIC_EXAMPLE_CLI from 'products/data_catalog/mcp/instructions/metric-example-cli.md'
import METRIC_ROUTING_EMPTY from 'products/product_analytics/mcp/instructions/metric-routing-empty.md'
import METRIC_ROUTING from 'products/product_analytics/mcp/instructions/metric-routing.md'

export const METRIC_LIST_TOOL = 'metric-list'

export type MetricCatalogMode = 'lookup' | 'empty'

export function resolveMetricCatalogMode(content: MetricCatalogContent | undefined): MetricCatalogMode {
    return content?.hasMetrics === false ? 'empty' : 'lookup'
}

export function metricCatalogPromptVars(mode: MetricCatalogMode): Record<string, string> {
    if (mode === 'empty') {
        return {
            metric_routing: METRIC_ROUTING_EMPTY.trim(),
            metric_example_steps: METRIC_EXAMPLE_CLI_EMPTY.trim(),
            metric_example_steps_claude: METRIC_EXAMPLE_CLI_EMPTY.trim(),
            metric_change_example: METRIC_CHANGE_EXAMPLE_EMPTY.trim(),
        }
    }
    return {
        metric_routing: METRIC_ROUTING.trim(),
        metric_example_steps: METRIC_EXAMPLE_CLI.trim(),
        metric_example_steps_claude: METRIC_EXAMPLE_CLI_CLAUDE.trim(),
        metric_change_example: METRIC_CHANGE_EXAMPLE.trim(),
    }
}
