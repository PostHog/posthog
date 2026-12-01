import { PostgresRouter, PostgresUse } from '~/common/utils/db/postgres'
import { LazyLoader } from '~/common/utils/lazy-loader'
import { logger } from '~/common/utils/logger'
import { PubSub } from '~/common/utils/pubsub'
import { validTeamIds } from '~/common/utils/team-manager'

export type EmailTrackingConsentMode = 'off' | 'opt_out' | 'opt_in'

export type EmailSendingSuspensionCause = 'staff' | 'provider'

export type TeamWorkflowsConfig = {
    capture_workflows_engagement_events: boolean
    email_tracking_consent_mode: EmailTrackingConsentMode
    email_sending_suspended: boolean
    ses_tenant_provider_suspended: boolean
    email_sending_tier: number
    marketing_frequency_cap_max_messages: number | null
    marketing_frequency_cap_window_days: number | null
    marketing_frequency_cap_hold_hours: number | null
    email_workflow_run_link_tag_enabled: boolean
}

export type FrequencyCap = { max_messages: number | null; window_days: number | null; hold_hours: number | null }

const DEFAULT_CONFIG: TeamWorkflowsConfig = {
    capture_workflows_engagement_events: false,
    email_tracking_consent_mode: 'off',
    email_sending_suspended: false,
    ses_tenant_provider_suspended: false,
    email_sending_tier: 0,
    marketing_frequency_cap_max_messages: null,
    marketing_frequency_cap_window_days: null,
    marketing_frequency_cap_hold_hours: null,
    email_workflow_run_link_tag_enabled: true,
}

export class TeamWorkflowsConfigService {
    private lazyLoader: LazyLoader<TeamWorkflowsConfig>

    constructor(
        private postgres: Pick<PostgresRouter, 'query'>,
        pubSub: PubSub
    ) {
        this.lazyLoader = new LazyLoader({
            name: 'team_workflows_config',
            refreshAgeMs: 2 * 60 * 1000,
            refreshJitterMs: 30 * 1000,
            loader: async (teamIds) => await this.fetchConfigs(teamIds),
        })
        pubSub.on<{ teamId: number }>('reload-team-workflows-config', ({ teamId }) => {
            this.lazyLoader.markForRefresh(String(teamId))
        })
    }

    public async get(teamId: number): Promise<TeamWorkflowsConfig> {
        return (await this.lazyLoader.get(String(teamId))) ?? DEFAULT_CONFIG
    }

    public async shouldCaptureEngagementEvents(teamId: number): Promise<boolean> {
        const config = await this.get(teamId)
        return config.capture_workflows_engagement_events
    }

    public async getEmailTrackingConsentMode(teamId: number): Promise<EmailTrackingConsentMode> {
        const config = await this.get(teamId)
        return config.email_tracking_consent_mode
    }

    public async getEmailSendingSuspension(teamId: number): Promise<EmailSendingSuspensionCause | null> {
        try {
            const config = await this.get(teamId)
            if (config.email_sending_suspended) {
                return 'staff'
            }
            if (config.ses_tenant_provider_suspended) {
                return 'provider'
            }
            return null
        } catch (error) {
            logger.error('[TeamWorkflowsConfig] Failed to check email sending suspension', { teamId, error })
            return null
        }
    }

    public async getEmailSendingTier(teamId: number): Promise<number | null> {
        try {
            const config = await this.get(teamId)
            return config.email_sending_tier
        } catch (error) {
            logger.error('[TeamWorkflowsConfig] Failed to read email sending tier', { teamId, error })
            return null
        }
    }

    public async getFrequencyCap(teamId: number): Promise<FrequencyCap> {
        const config = await this.get(teamId)
        return {
            max_messages: config.marketing_frequency_cap_max_messages,
            window_days: config.marketing_frequency_cap_window_days,
            hold_hours: config.marketing_frequency_cap_hold_hours,
        }
    }

    public async tagsEmailLinksWithWorkflowRun(teamId: number): Promise<boolean> {
        const config = await this.get(teamId)
        return config.email_workflow_run_link_tag_enabled
    }

    private async fetchConfigs(teamIds: string[]): Promise<Record<string, TeamWorkflowsConfig>> {
        const result = await this.postgres.query<{
            team_id: number
            capture_workflows_engagement_events: boolean
            email_tracking_consent_mode: EmailTrackingConsentMode
            email_sending_suspended: boolean
            ses_tenant_provider_suspended: boolean
            email_sending_tier: number
            marketing_frequency_cap_max_messages: number | null
            marketing_frequency_cap_window_days: number | null
            marketing_frequency_cap_hold_hours: number | null
            email_workflow_run_link_tag_enabled: boolean
        }>(
            PostgresUse.COMMON_READ,
            `SELECT team_id, capture_workflows_engagement_events, email_tracking_consent_mode,
                    email_sending_suspended_at IS NOT NULL AS email_sending_suspended,
                    ses_tenant_sending_status = 'DISABLED' AS ses_tenant_provider_suspended,
                    email_sending_tier, marketing_frequency_cap_max_messages, marketing_frequency_cap_window_days,
                    marketing_frequency_cap_hold_hours, email_workflow_run_link_tag_enabled
             FROM workflows_teamworkflowsconfig
             WHERE team_id = ANY($1)`,
            [validTeamIds(teamIds)],
            'fetch-team-workflows-configs'
        )

        const configs: Record<string, TeamWorkflowsConfig> = {}
        for (const teamId of teamIds) {
            configs[teamId] = DEFAULT_CONFIG
        }
        for (const row of result.rows) {
            configs[String(row.team_id)] = {
                capture_workflows_engagement_events: row.capture_workflows_engagement_events,
                email_tracking_consent_mode: row.email_tracking_consent_mode ?? 'off',
                email_sending_suspended: row.email_sending_suspended,
                ses_tenant_provider_suspended: row.ses_tenant_provider_suspended,
                email_sending_tier: row.email_sending_tier ?? 0,
                marketing_frequency_cap_max_messages: row.marketing_frequency_cap_max_messages,
                marketing_frequency_cap_window_days: row.marketing_frequency_cap_window_days,
                marketing_frequency_cap_hold_hours: row.marketing_frequency_cap_hold_hours,
                email_workflow_run_link_tag_enabled: row.email_workflow_run_link_tag_enabled,
            }
        }
        return configs
    }
}
