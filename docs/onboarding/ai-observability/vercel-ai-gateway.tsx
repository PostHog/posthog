import {
    OnboardingComponentsContext,
    createInstallation,
} from 'scenes/settings/environment/OnboardingDocsContentWrapper'

import { StepDefinition } from '../steps'
import { getOpenAICompatibleSteps } from './_snippets/openai-compatible'

const VERCEL_DRAINS_SETTINGS =
    'https://vercel.com/d?to=%2F%5Bteam%5D%2F%7E%2Fsettings%2Fdrains&title=Go+to+Drains+settings'
const VERCEL_TRACE_DRAINS_GUIDE = 'https://vercel.com/docs/ai-gateway/observability-and-spend/trace-drains'
const VERCEL_USER_AND_TAGS_GUIDE =
    'https://vercel.com/docs/ai-gateway/observability-and-spend/custom-reporting#applying-user-and-tag-info-to-requests'

const getSendTracesStep = (ctx: OnboardingComponentsContext): StepDefinition => {
    const { CodeBlock, Markdown, dedent } = ctx

    return {
        title: 'Choose how to send traces',
        badge: 'required',
        content: (
            <>
                <Markdown>
                    {dedent`
                        You can send Vercel AI Gateway requests to PostHog in two ways. If you use both, each request reaches PostHog twice.

                        - **Trace drain:** you add PostHog as a drain in Vercel, with no code changes. Each gateway request arrives with its model, tokens, cost, and latency, but without prompts or responses. Trace drains need a Vercel Pro or Enterprise plan, and Vercel bills them per trace.
                        - **PostHog SDK:** you wrap your OpenAI client with the PostHog SDK. You also get prompts and responses, and you can add custom properties. Skip this step and follow the steps below.

                        To add a trace drain, open **Team Settings** > [**Drains**](${VERCEL_DRAINS_SETTINGS}) in Vercel and click **Add Drain**.

                        1. **Data type:** AI Gateway.
                        2. **Projects:** pick the projects whose requests you want in PostHog.
                        3. **Sampling rate:** keep 100% to see every request and its cost. At a lower rate, PostHog only gets that share of your requests.
                        4. **Destination:** Custom Endpoint. Either format works. Set the **Endpoint URL** to:
                    `}
                </Markdown>

                <CodeBlock language="text" code="<ph_client_api_host>/i/v0/ai/otel" />

                <Markdown>Add this line under **Custom Headers**:</Markdown>

                <CodeBlock language="text" code="Authorization: Bearer <ph_project_token>" />

                <Markdown>
                    {dedent`
                        Click **Create Drain**. Vercel tests the endpoint, then sends a trace for each gateway request.

                        Each request shows up in PostHog as a generation. Its cost is the amount Vercel charged for it. For requests that use your own provider key (BYOK), your provider bills you directly, so PostHog estimates the cost from the model and tokens. Each provider call also gets a span, so you can see when a request fell back to another provider.

                        To link requests to your users, set a [user and tags](${VERCEL_USER_AND_TAGS_GUIDE}) on your gateway requests. PostHog uses the user as the distinct ID. Vercel's [trace drains guide](${VERCEL_TRACE_DRAINS_GUIDE}) lists every span and attribute.
                    `}
                </Markdown>
            </>
        ),
    }
}

export const getVercelAIGatewaySteps = (ctx: OnboardingComponentsContext): StepDefinition[] => [
    getSendTracesStep(ctx),
    ...getOpenAICompatibleSteps(ctx, {
        label: 'Vercel AI Gateway',
        slug: 'vercel-ai-gateway',
        baseUrl: 'https://ai-gateway.vercel.sh/v1',
        apiKeyPlaceholder: '<your_api_key>',
        defaultModel: 'gpt-5-mini',
    }),
]

export const VercelAIGatewayInstallation = createInstallation(getVercelAIGatewaySteps)
