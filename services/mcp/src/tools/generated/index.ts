// AUTO-GENERATED — do not edit
import type { ToolBase, ZodObjectAny } from '@/tools/types'

import { GENERATED_TOOLS as access_control } from './access_control'
import { GENERATED_TOOLS as actions } from './actions'
import { GENERATED_TOOLS as aeo } from './aeo'
import { GENERATED_TOOLS as ai_observability } from './ai_observability'
import { GENERATED_TOOLS as alerts } from './alerts'
import { GENERATED_TOOLS as alerts_platform } from './alerts_platform'
import { GENERATED_TOOLS as annotations } from './annotations'
import { GENERATED_TOOLS as autoresearch } from './autoresearch'
import { GENERATED_TOOLS as batch_exports } from './batch_exports'
import { GENERATED_TOOLS as billing } from './billing'
import { GENERATED_TOOLS as business_knowledge } from './business_knowledge'
import { GENERATED_TOOLS as canvas } from './canvas'
import { GENERATED_TOOLS as cdp_function_templates } from './cdp_function_templates'
import { GENERATED_TOOLS as cdp_functions } from './cdp_functions'
import { GENERATED_TOOLS as cohorts } from './cohorts'
import { GENERATED_TOOLS as context_layer } from './context_layer'
import { GENERATED_TOOLS as conversations } from './conversations'
import { GENERATED_TOOLS as core } from './core'
import { GENERATED_TOOLS as cross_project_dashboards } from './cross_project_dashboards'
import { GENERATED_TOOLS as customer_analytics } from './customer_analytics'
import { GENERATED_TOOLS as dashboards } from './dashboards'
import { GENERATED_TOOLS as data_catalog } from './data_catalog'
import { GENERATED_TOOLS as data_modeling_alerts } from './data_modeling_alerts'
import { GENERATED_TOOLS as data_quality } from './data_quality'
import { GENERATED_TOOLS as data_warehouse } from './data_warehouse'
import { GENERATED_TOOLS as docs } from './docs'
import { GENERATED_TOOLS as early_access_features } from './early_access_features'
import { GENERATED_TOOLS as email_templates } from './email_templates'
import { GENERATED_TOOLS as endpoints } from './endpoints'
import { GENERATED_TOOLS as engineering_analytics } from './engineering_analytics'
import { GENERATED_TOOLS as error_tracking } from './error_tracking'
import { GENERATED_TOOLS as error_tracking_alerts } from './error_tracking_alerts'
import { GENERATED_TOOLS as experiments } from './experiments'
import { GENERATED_TOOLS as feature_flags } from './feature_flags'
import { GENERATED_TOOLS as field_notes } from './field_notes'
import { GENERATED_TOOLS as groups } from './groups'
import { GENERATED_TOOLS as health_issues } from './health_issues'
import { GENERATED_TOOLS as integrations } from './integrations'
import { GENERATED_TOOLS as logs } from './logs'
import { GENERATED_TOOLS as managed_migrations } from './managed_migrations'
import { GENERATED_TOOLS as marketing_analytics } from './marketing_analytics'
import { GENERATED_TOOLS as mcp_analytics } from './mcp_analytics'
import { GENERATED_TOOLS as mcp_store } from './mcp_store'
import { GENERATED_TOOLS as messaging } from './messaging'
import { GENERATED_TOOLS as metrics } from './metrics'
import { GENERATED_TOOLS as notebooks } from './notebooks'
import { GENERATED_TOOLS as persons } from './persons'
import { GENERATED_TOOLS as platform_alerts } from './platform_alerts'
import { GENERATED_TOOLS as platform_features } from './platform_features'
import { GENERATED_TOOLS as posthog_ai } from './posthog_ai'
import { GENERATED_TOOLS as product_analytics } from './product_analytics'
import { GENERATED_TOOLS as proxyRecords } from './proxy-records'
import { GENERATED_TOOLS as queryWrappers } from './query-wrappers'
import { GENERATED_TOOLS as release } from './release'
import { GENERATED_TOOLS as reminders } from './reminders'
import { GENERATED_TOOLS as replay_vision } from './replay_vision'
import { GENERATED_TOOLS as review_hog } from './review_hog'
import { GENERATED_TOOLS as session_replay } from './session_replay'
import { GENERATED_TOOLS as signals } from './signals'
import { GENERATED_TOOLS as skills } from './skills'
import { GENERATED_TOOLS as stamphog } from './stamphog'
import { GENERATED_TOOLS as streamlit_apps } from './streamlit_apps'
import { GENERATED_TOOLS as subscriptions } from './subscriptions'
import { GENERATED_TOOLS as surveys } from './surveys'
import { GENERATED_TOOLS as tasks } from './tasks'
import { GENERATED_TOOLS as today } from './today'
import { GENERATED_TOOLS as tracing } from './tracing'
import { GENERATED_TOOLS as transactional_email_log } from './transactional_email_log'
import { GENERATED_TOOLS as ui_customization } from './ui_customization'
import { GENERATED_TOOLS as visual_review } from './visual_review'
import { GENERATED_TOOLS as warehouse_alerts } from './warehouse_alerts'
import { GENERATED_TOOLS as warehouse_destinations } from './warehouse_destinations'
import { GENERATED_TOOLS as warehouse_sources } from './warehouse_sources'
import { GENERATED_TOOLS as warehouse_suggestions } from './warehouse_suggestions'
import { GENERATED_TOOLS as web_analytics } from './web_analytics'
import { GENERATED_TOOLS as wizard } from './wizard'
import { GENERATED_TOOLS as workflow_email_log } from './workflow_email_log'
import { GENERATED_TOOLS as workflows } from './workflows'

export const GENERATED_TOOL_MAP: Record<string, () => ToolBase<ZodObjectAny>> = {
    ...access_control,
    ...actions,
    ...aeo,
    ...ai_observability,
    ...alerts,
    ...alerts_platform,
    ...annotations,
    ...autoresearch,
    ...batch_exports,
    ...billing,
    ...business_knowledge,
    ...canvas,
    ...cdp_function_templates,
    ...cdp_functions,
    ...cohorts,
    ...context_layer,
    ...conversations,
    ...core,
    ...cross_project_dashboards,
    ...customer_analytics,
    ...dashboards,
    ...data_catalog,
    ...data_modeling_alerts,
    ...data_quality,
    ...data_warehouse,
    ...docs,
    ...early_access_features,
    ...email_templates,
    ...endpoints,
    ...engineering_analytics,
    ...error_tracking,
    ...error_tracking_alerts,
    ...experiments,
    ...feature_flags,
    ...field_notes,
    ...groups,
    ...health_issues,
    ...integrations,
    ...logs,
    ...managed_migrations,
    ...marketing_analytics,
    ...mcp_analytics,
    ...mcp_store,
    ...messaging,
    ...metrics,
    ...notebooks,
    ...persons,
    ...platform_alerts,
    ...platform_features,
    ...posthog_ai,
    ...product_analytics,
    ...proxyRecords,
    ...queryWrappers,
    ...release,
    ...reminders,
    ...replay_vision,
    ...review_hog,
    ...session_replay,
    ...signals,
    ...skills,
    ...stamphog,
    ...streamlit_apps,
    ...subscriptions,
    ...surveys,
    ...tasks,
    ...today,
    ...tracing,
    ...transactional_email_log,
    ...ui_customization,
    ...visual_review,
    ...warehouse_alerts,
    ...warehouse_destinations,
    ...warehouse_sources,
    ...warehouse_suggestions,
    ...web_analytics,
    ...wizard,
    ...workflow_email_log,
    ...workflows,
}
