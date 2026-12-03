import type { CommonConfig } from '~/common/config'
import { PostgresRouter } from '~/common/utils/db/postgres'
import { logger } from '~/common/utils/logger'
import type { TeamManager } from '~/common/utils/team-manager'

import { EncryptedFields } from '../../utils/encryption-utils'
import { CredentialsServiceClient } from './credentials-service-client'
import { IntegrationSource } from './integration-source'
import { PostgresIntegrationSource } from './postgres-integration-source'
import {
    SHADOW_CREDENTIALS_CALLER,
    ShadowIntegrationSource,
    ShadowTeamIdentity,
    posthogShadowFlagEvaluator,
} from './shadow-integration-source'

// A process with no `CLOUD_DEPLOYMENT` (local development, tests) still sends a region value.
const UNKNOWN_REGION = 'unknown'

export type IntegrationSourceConfig = Pick<
    CommonConfig,
    'CLOUD_DEPLOYMENT' | 'CREDENTIALS_SERVICE_URL' | 'CREDENTIALS_SERVICE_INTEGRATIONS_SIGNING_KEY_PATH'
>

export type IntegrationSourceDeps = {
    postgres: PostgresRouter
    encryptedFields: EncryptedFields
    teamManager: Pick<TeamManager, 'getTeam'>
    config: IntegrationSourceConfig
}

/** Maps the cached team to the identity that the shadow flags need. A missing team gives null. */
export function shadowTeamLookup(
    teamManager: Pick<TeamManager, 'getTeam'>
): (teamId: number) => Promise<ShadowTeamIdentity | null> {
    return async (teamId) => {
        const team = await teamManager.getTeam(teamId)
        return team ? { id: team.id, uuid: team.uuid, organizationId: team.organization_id } : null
    }
}

/**
 * Builds the integration source of one CDP process. It returns the plain Postgres source, unless
 * the credentials service client is configured: then the Postgres source gets the shadow wrapper.
 */
export function createIntegrationSource({
    postgres,
    encryptedFields,
    teamManager,
    config,
}: IntegrationSourceDeps): IntegrationSource {
    const primary = new PostgresIntegrationSource(postgres, encryptedFields)
    const client = new CredentialsServiceClient(config, SHADOW_CREDENTIALS_CALLER)

    if (!client.isConfigured()) {
        logger.info('ℹ️', 'Integration source ready', { source: primary.name })
        return primary
    }

    logger.info('ℹ️', 'Integration source ready', { source: 'shadow', primary: primary.name })
    return new ShadowIntegrationSource({
        primary,
        client,
        getTeam: shadowTeamLookup(teamManager),
        evaluateFlags: posthogShadowFlagEvaluator(config.CLOUD_DEPLOYMENT ?? UNKNOWN_REGION),
    })
}
