import {
    appHostFact,
    CREATE_CLIENT_STEP,
    HANDLE_ERROR_STEP,
    IDEMPOTENCY_KEY_FIELD,
    INSTALL_SDK_STEP,
    NODE_LOCAL_EVALUATION_NOTE,
    RETRY_STEP,
    SECRET_KEY_FACT,
    verifiedFromFact,
} from '../../../mcp/sendFromCodeSteps'

export interface SendFromCodePromptInput {
    projectToken: string
    host: string
    appHost: string | null
    secretKeysUrl: string
    from: string | null
}

export function sendFromCodePrompt({
    projectToken,
    host,
    appHost,
    secretKeysUrl,
    from,
}: SendFromCodePromptInput): string {
    return [
        'Add the first transactional email send to our server code with PostHog.',
        '',
        'Facts',
        `- PostHog project token: ${projectToken}`,
        `- PostHog host: ${host}`,
        ...(appHost ? [appHostFact(appHost)] : []),
        SECRET_KEY_FACT,
        `  If it is not set, ask me to create one at ${secretKeysUrl} and add it to our env file. Never commit it and never send it to the browser.`,
        from ? verifiedFromFact(from) : '- Leave out the from address. No sending domain is verified in PostHog yet.',
        '',
        'Steps',
        '1. Find the place in our server code where the first email belongs, such as right after sign-up or a password reset request. If more than one place fits, ask me.',
        `2. ${INSTALL_SDK_STEP}`,
        `3. ${CREATE_CLIENT_STEP}`,
        `   ${NODE_LOCAL_EVALUATION_NOTE}`,
        '   - a template key that names the email, such as "welcome". Each key shows up in PostHog with its own metrics.',
        "   - the recipient's address as to, and their PostHog distinct ID",
        '   - a subject and the html body',
        `   - ${IDEMPOTENCY_KEY_FIELD}`,
        `4. ${RETRY_STEP}`,
        `5. ${HANDLE_ERROR_STEP}`,
        '6. Show me the diff and tell me how to trigger the send once, so I can see it arrive in PostHog.',
    ].join('\n')
}
