import jwt from 'jsonwebtoken'

export enum PosthogJwtAudience {
    RECORDING_API = 'posthog:recording_api',
    RECORDING_API_STAFF = 'posthog:recording_api:staff',
    REPLAY_BLOCKS = 'posthog:replay:blocks',
    SUBSCRIPTION_PREFERENCES = 'posthog:messaging:subscription_preferences',
    WORKFLOWS_RESCHEDULE_PARKED = 'posthog:workflows:reschedule_parked',
    WORKFLOWS_CANCEL_INVOCATIONS = 'posthog:workflows:cancel_invocations',
    WORKFLOWS_CANCEL_BATCH = 'posthog:workflows:cancel_batch',
    WORKFLOWS_MANUAL_RUN = 'posthog:workflows:manual_run',
    WORKFLOWS_STEP_RESUME = 'posthog:workflows:step_resume',
    WORKFLOWS_SEND_TRANSACTIONAL_EMAIL = 'posthog:workflows:send_transactional_email',
    WORKFLOWS_MANAGE_TRANSACTIONAL_EMAIL = 'posthog:workflows:manage_transactional_email',
    WORKFLOWS_RESUME_BATCH = 'posthog:workflows:resume_batch',
    WORKFLOWS_SANDBOX_EMAIL_TEST = 'posthog:workflows:sandbox_email_test',
    WORKFLOWS_SCHEDULED_RUNS = 'posthog:workflows:scheduled_runs',
    CUSTOMER_TASKS_CREATE = 'posthog:customer-tasks:create',
    TASKS_CREATE = 'posthog:tasks:create',
    WORKFLOW_SCOUT_RUN = 'posthog:workflows:scout_run',
    WORKFLOW_CLASSIFY = 'posthog:workflows:classify',
    WORKFLOW_VISION_REQUEST = 'posthog:workflows:vision_request',
    WORKFLOW_ADD_TO_STATIC_COHORT = 'posthog:workflows:add_to_static_cohort',
    WORKFLOW_MESSAGE_OPT_OUT = 'posthog:workflows:message_opt_out',
    CONVERSATIONS_TICKETS = 'posthog:conversations:tickets',
    CUSTOMER_ANALYTICS_ACCOUNTS = 'posthog:customer_analytics:accounts',
}

export class JWT {
    private secrets: string[] = []

    constructor(commaSeparatedSaltKeys: string) {
        const saltKeys = parseJwtKeys(commaSeparatedSaltKeys)
        if (!saltKeys.length) {
            throw new Error('Encryption keys are not set')
        }
        this.secrets = saltKeys
    }

    sign(payload: object, audience: PosthogJwtAudience, options?: jwt.SignOptions): string {
        return jwt.sign(payload, this.secrets[0], { ...options, audience: audience })
    }

    verify(
        token: string,
        audience: PosthogJwtAudience,
        options?: jwt.VerifyOptions & { ignoreVerificationErrors?: boolean }
    ): string | jwt.Jwt | jwt.JwtPayload | undefined {
        let error: Error | undefined
        for (const secret of this.secrets) {
            try {
                const payload = jwt.verify(token, secret, { ...options, audience: audience })
                return payload
            } catch (e) {
                error = e
            }
        }
        if (options?.ignoreVerificationErrors) {
            return undefined
        }
        throw error
    }
}

export function parseJwtKeys(commaSeparatedSaltKeys: string): string[] {
    return commaSeparatedSaltKeys
        .split(',')
        .map((key) => key.trim())
        .filter((key) => key)
}

export function hasJwtKeys(commaSeparatedSaltKeys: string): boolean {
    return parseJwtKeys(commaSeparatedSaltKeys).length > 0
}

export function makeOptionalJwt(commaSeparatedSaltKeys: string): JWT | null {
    return hasJwtKeys(commaSeparatedSaltKeys) ? new JWT(commaSeparatedSaltKeys) : null
}
