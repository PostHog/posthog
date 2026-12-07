import { ApiConfig } from 'lib/api'
import { apiMutator } from 'lib/api-orval-mutator'
import { LemonBannerProps } from 'lib/lemon-ui/LemonBanner'
import type { EmailTemplate } from 'scenes/hog-functions/email-templater/types'

import { readySandboxSender } from '../Channels/sandboxSender'
import { getHogFlowsInvocationsCreateUrl } from '../generated/api'
import type { HogFlowInvocationApi } from '../generated/api.schemas'
import { OwnEmailAction, toSandboxAction, withSandboxEmail } from '../Workflows/hogflows/steps/email/emailStepVariants'
import { EmailTestContext, reportEmailTest } from '../Workflows/hogflows/steps/email/emailTestReport'
import { sandboxTestBanner, sandboxTestOutcome } from '../Workflows/hogflows/steps/email/sandboxTestResult'
import type { HogflowTestResult } from '../Workflows/hogflows/steps/types'
import { createExampleEvent } from '../Workflows/hogflows/testEventFactory'
import type { HogFlow, HogFlowAction } from '../Workflows/hogflows/types'
import { EXIT_NODE_ID, NEW_WORKFLOW, TRIGGER_NODE_ID } from '../Workflows/workflowLogic'

export const TEST_EMAIL_ACTION_ID = 'send_test_email'

export const TEST_SENDER_UNAVAILABLE = "The PostHog test sender isn't available for this project. Try again later."

export function emailTestFlow(name: string, teamId: number | null, emailAction: HogFlowAction): HogFlow {
    return {
        ...NEW_WORKFLOW,
        team_id: teamId ?? NEW_WORKFLOW.team_id,
        name: name || 'Test email',
        actions: [NEW_WORKFLOW.actions[0], emailAction, NEW_WORKFLOW.actions[1]],
        edges: [
            { from: TRIGGER_NODE_ID, to: TEST_EMAIL_ACTION_ID, type: 'continue' },
            { from: TEST_EMAIL_ACTION_ID, to: EXIT_NODE_ID, type: 'continue' },
        ],
    }
}

export interface TestSenderEmail {
    name: string
    email: Partial<EmailTemplate>
    templating: 'hog' | 'liquid'
    recipient: string
    variables: string[]
    surface: EmailTestContext['surface']
    messageCategoryType?: 'transactional'
    messageTemplateId?: string
    blockedReason?: () => string | null | Promise<string | null>
}

export async function sendFromTestSender({
    name,
    email,
    templating,
    recipient,
    variables,
    surface,
    messageCategoryType,
    messageTemplateId,
    blockedReason,
}: TestSenderEmail): Promise<HogflowTestResult> {
    const teamId = ApiConfig.getCurrentTeamId()
    if (!(await readySandboxSender(String(teamId), 'transactional_test'))) {
        throw new Error(TEST_SENDER_UNAVAILABLE)
    }
    // Setting up the sender waits on the network, and the email can change meanwhile.
    const reason = await blockedReason?.()
    if (reason) {
        throw new Error(reason)
    }
    const ownAction = {
        id: TEST_EMAIL_ACTION_ID,
        type: 'function_email',
        name: 'Send test email',
        description: '',
        created_at: 0,
        updated_at: 0,
        config: {
            template_id: 'template-email',
            ...(messageCategoryType ? { message_category_type: messageCategoryType } : {}),
            inputs: { email: { value: email, templating } },
        },
    } as OwnEmailAction
    const sandboxAction = withSandboxEmail(toSandboxAction(ownAction), { to: { email: recipient } })
    const configuration = emailTestFlow(name, teamId, sandboxAction)
    const invocation: Omit<HogFlowInvocationApi, 'configuration'> & { configuration: HogFlow } = {
        configuration,
        globals: {
            ...createExampleEvent(teamId, configuration.name, '$pageview', recipient),
            variables: Object.fromEntries(variables.map((variable) => [variable, variable])),
        },
        mock_async_functions: false,
        current_action_id: TEST_EMAIL_ACTION_ID,
        ...(messageTemplateId ? { message_template_id: messageTemplateId } : {}),
    }
    // The generated hogFlowsInvocationsCreate returns void because the endpoint has no response schema.
    const result = await apiMutator<HogflowTestResult>(getHogFlowsInvocationsCreateUrl(String(teamId), 'new'), {
        method: 'POST',
        body: JSON.stringify(invocation),
    })
    reportEmailTest(configuration, TEST_EMAIL_ACTION_ID, result, { surface })
    return result
}

export function testSenderResultBanner(result: HogflowTestResult): LemonBannerProps {
    const outcome = sandboxTestOutcome(result)
    return outcome
        ? sandboxTestBanner(outcome)
        : { type: 'error', children: result.errors?.join(', ') || "Couldn't send the test. Try again later." }
}
