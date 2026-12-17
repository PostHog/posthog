import { PlatformSupportConfig } from 'lib/components/SupportedPlatforms/types'
import { EitherMembershipLevel, FEATURE_FLAGS } from 'lib/constants'

import {
    AccessControlLevel,
    AccessControlResourceType,
    AvailableFeature,
    Realm,
    TeamPublicType,
    TeamType,
} from '~/types'

export type SettingsLogicProps = {
    logicKey?: string
    // Optional - if given, renders only the given level
    settingLevelId?: SettingLevelId
    // Optional - if given, renders only the given section
    sectionId?: SettingSectionId
    // Optional - if given, renders only the given setting
    settingId?: SettingId
}

export const SettingLevelIds = ['environment', 'project', 'organization', 'user'] as const
export type SettingLevelId = (typeof SettingLevelIds)[number]

export const SettingLevelNames: Record<SettingLevelId, string> = {
    environment: 'Environment',
    project: 'Project',
    organization: 'Organization',
    user: 'User',
} as const

export type SettingSectionId =
    // Environment
    | 'environment-details'
    | 'environment-access-control'
    | 'environment-activity-logs'
    | 'environment-ai-gateway-dev-mode'
    | 'environment-ai-observability'
    | 'environment-approvals'
    | 'environment-autocapture'
    | 'environment-business-knowledge'
    | 'environment-conversations'
    | 'environment-csp-reporting'
    | 'environment-customer-analytics'
    | 'environment-customization'
    | 'environment-data-quality'
    | 'environment-discussions'
    | 'environment-error-tracking'
    | 'environment-error-tracking-configuration'
    | 'environment-experiments'
    | 'environment-exports'
    | 'environment-feature-flags'
    | 'environment-heatmaps'
    | 'environment-integrations'
    | 'environment-slack-app'
    | 'environment-logs'
    | 'environment-marketing-analytics'
    | 'environment-max'
    | 'environment-privacy'
    | 'environment-product-analytics'
    | 'environment-replay'
    | 'environment-revenue-analytics'
    | 'environment-secret-api-keys'
    | 'environment-self-driving'
    | 'environment-trusted-workloads'
    | 'environment-surveys'
    | 'environment-task-agent-instructions'
    | 'environment-task-agents'
    | 'environment-ai-subscriptions'
    | 'environment-ai-usage'
    | 'environment-ai-cloud-environments'
    | 'environment-tracing'
    | 'environment-web-analytics'
    | 'environment-workflows'
    | 'environment-danger-zone'
    // Project (backward compat – remove when Environments are rolled out)
    | 'project-details'
    | 'project-access-control'
    | 'project-ai-observability'
    | 'project-autocapture'
    | 'project-customization'
    | 'project-integrations'
    | 'project-logs'
    | 'project-privacy'
    | 'project-product-analytics'
    | 'project-replay'
    | 'project-secret-api-keys'
    | 'project-surveys'
    | 'project-web-analytics'
    | 'project-danger-zone'
    // Organization
    | 'organization-details'
    | 'organization-authentication'
    | 'organization-billing'
    | 'organization-cimd-verification-tokens'
    | 'organization-integrations'
    | 'organization-legal-documents'
    | 'organization-members'
    | 'organization-service-accounts'
    | 'organization-oauth-apps'
    | 'organization-proxy'
    | 'organization-roles'
    | 'organization-security'
    | 'organization-ssf'
    | 'organization-startup-program'
    | 'organization-danger-zone'
    // User
    | 'user-profile'
    | 'user-api-keys'
    | 'user-connected-apps'
    | 'user-ai-gateway-dev-mode'
    | 'user-customization'
    | 'user-feature-previews'
    | 'user-notifications'
    | 'user-personal-integrations'
    | 'user-reminders'
    | 'user-danger-zone'
    // Standalone
    | 'mcp-analytics'
    | 'mcp-servers'
    | 'posthog-mcp'

export type SettingId =
    | '2fa'
    | 'activity-log-notifications'
    | 'activity-log-org-level-settings'
    | 'activity-log-settings'
    | 'ai-observability-byok'
    | 'ai-observability-parser-recipes'
    | 'ai-observability-eval-suggestions'
    | 'allow-impersonation'
    | 'approval-policies'
    | 'authentication-domains'
    | 'autocapture'
    | 'enforce-verified-domains'
    | 'autocapture-data-attributes'
    | 'banner'
    | 'base-currency'
    | 'bounce-rate-duration'
    | 'bounce-rate-page-view-mode'
    | 'business-knowledge-connect-agent'
    | 'business-knowledge-github-repos'
    | 'business-knowledge-learn-from-support'
    | 'business-model'
    | 'change-password'
    | 'change-requests'
    | 'changelog'
    | 'channel-type'
    | 'connected-apps'
    | 'ai-gateway-dev-mode'
    | 'ai-gateway-dev-mode-team-usage'
    | 'conversations-ai'
    | 'conversations-channels'
    | 'conversations-general'
    | 'conversations-imports'
    | 'conversations-learn-from-support'
    | 'conversations-macros'
    | 'conversations-notifications'
    | 'cookieless-server-hash-mode'
    | 'core-memory'
    | 'csp-reporting'
    | 'custom-bot-definitions'
    | 'customer-analytics-accounts'
    | 'customer-analytics-calendar-sync'
    | 'customer-analytics-dashboard-events'
    | 'customer-analytics-event-stream'
    | 'customer-analytics-group-properties'
    | 'customer-analytics-person-properties'
    | 'customer-analytics-track-rules'
    | 'customer-analytics-usage-metrics'
    | 'customization-irl'
    | 'data-quality-materialization-gate'
    | 'data-theme'
    | 'datacapture'
    | 'date-and-time'
    | 'data-deletion-requests'
    | 'dead-clicks-autocapture'
    | 'details'
    | 'discussion-mention-integrations'
    | 'display-name'
    | 'environment-access-control'
    | 'environment-delete'
    | 'environment-experiment-confidence-level'
    | 'environment-experiment-cuped-enabled'
    | 'environment-experiment-cuped-lookback-days'
    | 'environment-experiment-matured-users'
    | 'environment-experiment-mde'
    | 'environment-experiment-recalculation-time'
    | 'environment-experiment-sequential-testing-enabled'
    | 'environment-experiment-sequential-tuning-parameter'
    | 'environment-experiment-stats-method'
    | 'environment-secret-api-keys'
    | 'environment-trusted-workloads'
    | 'error-tracking-ai-features'
    | 'error-tracking-alerting'
    | 'error-tracking-auto-assignment'
    | 'error-tracking-custom-grouping'
    | 'error-tracking-exception-autocapture'
    | 'error-tracking-general'
    | 'error-tracking-import'
    | 'error-tracking-ingestion-controls'
    | 'error-tracking-integrations'
    | 'error-tracking-platform-alerts'
    | 'error-tracking-rate-limits'
    | 'error-tracking-releases'
    | 'error-tracking-severity-rules'
    | 'error-tracking-spike-detection'
    | 'error-tracking-suppression-rules'
    | 'error-tracking-symbol-sets'
    | 'error-tracking-tag-rules'
    | 'error-tracking-user-groups'
    | 'feature-flag-confirmation'
    | 'feature-flag-default-evaluation-contexts'
    | 'feature-flag-default-release-conditions'
    | 'feature-flag-evaluation-context-suggestions'
    | 'feature-flag-require-tags'
    | 'feature-flag-request-blocklist'
    | 'feature-flag-replication'
    | 'feature-flag-request-allowlist'
    | 'feature-flag-require-evaluation-contexts'
    | 'feature-flags-interface'
    | 'feature-previews'
    | 'feature-previews-coming-soon'
    | 'group-analytics'
    | 'heatmaps'
    | 'heatmap-screenshot-cookie'
    | 'heatmaps-capture'
    | 'hedgehog-mode'
    | 'human-friendly-comparison-periods'
    | 'integration-error-tracking'
    | 'integration-github'
    | 'integration-gitlab'
    | 'integration-ip-allowlist'
    | 'integration-linear'
    | 'integration-other'
    | 'integration-slack'
    | 'slack-app'
    | 'integration-webhooks'
    | 'internal-user-filtering'
    | 'invites'
    | 'js-snippet-version'
    | 'logs'
    | 'logs-alerting'
    | 'logs-distinct-id-attribute-key'
    | 'logs-drop-rules'
    | 'logs-json-parse'
    | 'logs-json-parse-attribute'
    | 'logs-metric-rules'
    | 'logs-pattern-message-keys'
    | 'logs-pii-scrub'
    | 'logs-retention'
    | 'logs-session-id-attribute-keys'
    | 'marketing-settings'
    | 'mcp-analytics-custom-harnesses'
    | 'mcp-servers-manage'
    | 'members'
    | 'member-notifications'
    | 'service-accounts'
    | 'notifications'
    | 'optout'
    | 'organization-admin-notice'
    | 'organization-ai-consent'
    | 'organization-ai-training-opt-out'
    | 'organization-desktop-beta-terms'
    | 'organization-cimd-verification-tokens-list'
    | 'organization-default-role'
    | 'organization-delete'
    | 'organization-display-name'
    | 'organization-events-retention'
    | 'organization-experiment-stats-method'
    | 'organization-id'
    | 'organization-integrations-list'
    | 'organization-ip-anonymization-default'
    | 'organization-ip-restrictions'
    | 'organization-member-notice'
    | 'organization-oauth-apps-list'
    | 'organization-proxy'
    | 'organization-roles'
    | 'organization-security'
    | 'organization-ssf'
    | 'organization-mcp-access'
    | 'organization-personal-api-keys'
    | 'passkeys'
    | 'login-sessions'
    | 'path-cleaning'
    | 'person-display-name'
    | 'person-last-seen-at'
    | 'personal-api-keys'
    | 'personal-integrations-github'
    | 'personal-integrations-slack'
    | 'personal-integrations-posthog'
    | 'persons-join-mode'
    | 'reminders'
    | 'persons-on-events'
    | 'posthog-mcp-configure'
    | 'profile-picture'
    | 'project-delete'
    | 'project-events-retention'
    | 'project-events-table'
    | 'project-move'
    | 'realtime-notifications'
    | 'posthog-ai-browser-notifications'
    | 'replay'
    | 'replay-ai-config'
    | 'replay-authorized-domains'
    | 'replay-canvas-capture'
    | 'replay-ingestion'
    | 'replay-integrations'
    | 'replay-log-capture'
    | 'replay-masking'
    | 'replay-network'
    | 'replay-network-headers-payloads'
    | 'replay-retention'
    | 'replay-triggers'
    | 'revenue-analytics-events'
    | 'revenue-analytics-external-data-sources'
    | 'revenue-analytics-filter-test-accounts'
    | 'revenue-base-currency'
    | 'saml-configuration'
    | 'oidc-configuration'
    | 'scim-configuration'
    | 'session-table-version'
    | 'snippet'
    | 'snippet-v2'
    | 'surveys-default-appearance'
    | 'surveys-interface'
    | 'task-agent-my-instructions'
    | 'task-agent-my-preference'
    | 'ai-subscription-codex'
    | 'task-agent-project-instructions'
    | 'self-driving-autonomy'
    | 'self-driving-code-access'
    | 'self-driving-notifications'
    | 'self-driving-steering'
    | 'self-driving-usage'
    | 'ai-usage-spend'
    | 'ai-cloud-environments'
    | 'ai-cloud-custom-images'
    | 'task-comments-slack-dm'
    | 'task-agent-other-settings'
    | 'task-agent-new-task-defaults'
    | 'task-agent-project-default'
    | 'theme'
    | 'tracing-distinct-id-attribute-keys'
    | 'tracing-retention'
    | 'tracing-session-id-attribute-keys'
    | 'ui-sounds'
    | 'user-delete'
    | 'user-groups'
    | 'variables'
    | 'web-analytics-achievements'
    | 'web-analytics-authorized-urls'
    | 'web-analytics-opt-in-pre-aggregated-tables-and-api'
    | 'web-analytics-pre-aggregated-tables'
    | 'web-revenue-events'
    | 'web-vitals-autocapture'
    | 'workflows-frequency-cap'
    | 'workflows-ai-task-limits'
    | 'workflows-replay-vision-limits'
    | 'workflows-email-tracking-consent'
    | 'workflows-utm-defaults'
    | 'workflows-email-run-link-tag'
    | 'workflows-engagement-events'
    | 'xaa-configuration'

type FeatureFlagKey = keyof typeof FEATURE_FLAGS

export type Setting = {
    id: SettingId
    title: JSX.Element | string | null
    description?: JSX.Element | string
    component: JSX.Element
    searchTerm?: string
    hideOn?: Realm[]

    /**
     * Feature flag to gate the setting being shown.
     * If prefixed with !, the condition is inverted - the setting will only be shown if the is flag false.
     * When an array is provided, the setting will be shown if ALL of the conditions are met.
     * When a tuple is provided, the setting will be shown if the feature flag is enabled and the value matches the given value.
     */
    flag?:
        | FeatureFlagKey
        | `!${FeatureFlagKey}`
        | (FeatureFlagKey | `!${FeatureFlagKey}`)[]
        | [[FeatureFlagKey, string | boolean]]

    /**
     * defaults to true if not provided
     * can check if a team should have access to a setting and return false if not
     */
    allowForTeam?: (team: TeamType | TeamPublicType | null) => boolean

    /**
     * Shows the setting only to organization admins and owners.
     * Use it for an organization-scoped API, because a project admin can be an ordinary organization member.
     */
    organizationAdminOnly?: boolean

    /** Shows the setting only to PostHog staff. The API it calls must enforce the same check. */
    staffOnly?: boolean

    /**
     * If true, this setting will be hidden when viewing all settings (no specific section selected),
     * but will still appear when viewing its specific section directly
     */
    hideWhenNoSection?: boolean

    /** Additional search terms that help users find this setting (e.g. ['ip', 'anonymize', 'gdpr']) */
    keywords?: string[]

    /** Plaintext description for search indexing when `description` is JSX */
    searchDescription?: string

    /** URL to relevant PostHog documentation */
    docsUrl?: string

    /** Platform/SDK availability rendered as badges to the right of the title */
    platformSupport?: PlatformSupportConfig
}

export interface SettingSection extends Pick<Setting, 'flag'> {
    id: SettingSectionId
    to?: string
    title: JSX.Element | string
    hideSelfHost?: boolean
    level: SettingLevelId
    settings: Setting[]
    minimumAccessLevel?: EitherMembershipLevel
    searchValue?: string

    /**
     * Additional search terms that help users find this section and the settings inside it
     * (e.g. ['usage', 'invoice'] on Billing). A section that is a top-level link has no settings
     * to carry keywords of its own, so this is the only way to make it answer to a synonym.
     */
    keywords?: string[]

    /**
     * If the setting is restricted, the resource type and minimum access level
     * that are required to access the setting
     */
    accessControl?: {
        resourceType: AccessControlResourceType
        minimumAccessLevel: AccessControlLevel
    }

    /**
     * Optional group name to organize sections under collapsible headers.
     * Sections with the same group will be nested under a group header.
     */
    group?: string

    /**
     * When true, the section is hidden from the settings page navigation and search
     * but remains accessible when referenced directly via sectionId (e.g. from a
     * product's own configuration scene).
     */
    hideFromNavigation?: boolean

    /**
     * Gate every setting in the section behind one billing feature. The section renders a single
     * upsell when the feature is unavailable. Use this instead of a `PayGateMini` inside each
     * setting's component, which stacks one identical upsell card per setting on the page.
     */
    payGate?: SettingSectionPayGate

    /**
     * Where to send a reader who cannot open this section, shown as the next step when the section
     * is gated off. `label` is user-facing copy.
     */
    unavailableFallback?: { sectionId: SettingSectionId; label: string }
}

/** Why a section the reader asked for is not there, and where to go instead. */
export interface UnavailableSection {
    id: SettingSectionId
    title: JSX.Element | string
    reason: 'not-enabled' | 'admin-only'
    fallback: { sectionId: SettingSectionId; label: string } | null
}

export interface SettingSectionPayGate {
    feature: AvailableFeature

    /** Identifies this surface in pay gate analytics, since one feature can gate several places. */
    featureDetail?: string

    /** When true, impersonated staff see the settings rather than the upsell. */
    bypassForImpersonation?: boolean
}
