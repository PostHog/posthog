// Product views cannot resolve the SDK from their own folders, so they take its type from here.
export type { App as McpApp } from '@modelcontextprotocol/ext-apps'
export { AppToolError, callAppTool } from './callAppTool'
export { setAppEventSink, trackAppEvent } from './appEvents'
export { DataTable, type DataTableProps, type DataTableColumn } from './DataTable'
export { DescriptionList, type DescriptionListProps, type DescriptionListItem } from './DescriptionList'
export { ListDetailView, type ListDetailViewProps } from './ListDetailView'
export { emptyStateIllustration, type EmptyStateIllustrationType } from './illustrations/emptyStateIllustrations'
export { cn, formatDate } from './utils'
export { useHostDisplayMode, type HostDisplayMode } from './useHostDisplayMode'
export {
    CHART_COLORS,
    CHART_THEME,
    FUNNEL_COLOR,
    LIFECYCLE_COLORS,
    colorAt,
    lifecycleColor,
} from '../components/charts/theme'
