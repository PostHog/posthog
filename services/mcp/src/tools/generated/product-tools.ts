// AUTO-GENERATED — do not edit
import type { ToolBase, ZodObjectAny } from '@/tools/types'

import explainChart from 'products/product_analytics/mcp/tools/explain-chart'
import explainChartSave from 'products/product_analytics/mcp/tools/explain-chart-save'

export const PRODUCT_TOOL_MAP: Record<string, () => ToolBase<ZodObjectAny>> = {
    'explain-chart': explainChart,
    'explain-chart-save': explainChartSave,
}
