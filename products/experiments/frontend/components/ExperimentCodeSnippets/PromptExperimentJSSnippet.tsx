import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { PROMPT_SNIPPET_PREVIEW_LINES } from './constants'
import { PromptSnippetProps } from './types'

export function PromptExperimentJSSnippet({ flagKey, onCopy }: PromptSnippetProps): JSX.Element {
    return (
        <CodeSnippet
            language={Language.TypeScript}
            wrap
            compact
            onCopy={onCopy}
            maxLinesWithoutExpansion={PROMPT_SNIPPET_PREVIEW_LINES}
        >
            {`import { PostHog } from 'posthog-node'
import { OpenAI } from '@posthog/ai/openai'
import { Prompts } from '@posthog/ai/prompts'

const posthog = new PostHog(process.env.POSTHOG_API_KEY!, {
    host: 'https://us.posthog.com', // Replace with your PostHog host (e.g. https://eu.posthog.com for EU Cloud, or your self-hosted URL)
    personalApiKey: process.env.POSTHOG_PERSONAL_API_KEY,
})

const distinctId = '<your-user-id>'
const flagKey = '${flagKey}'

// 1. Evaluate the flag and read the variant payload — each variant carries its own
//    { prompt_name, prompt_version } payload set when the experiment was created.
//    getFeatureFlagResult emits the $feature_flag_called exposure event the experiment
//    metric joins against — without it the results page stays blank.
const result = await posthog.getFeatureFlagResult(flagKey, distinctId)
let payload = result?.payload
if (!payload) {
    throw new Error(\`No payload set for flag \${flagKey}; was this experiment created via /create_from_prompt/?\`)
}
if (typeof payload === 'string') {
    payload = JSON.parse(payload)
}

const promptName: string = payload.prompt_name
const promptVersion: number = Number(payload.prompt_version)

// 2. Fetch and compile the prompt
const prompts = new Prompts(posthog)
const prompt = await prompts.get(promptName, { version: promptVersion })
const systemPrompt = prompts.compile(prompt, {})

// 3. Call the LLM — the wrapper auto-emits $ai_generation
const client = new OpenAI({ apiKey: process.env.OPENAI_API_KEY!, posthog })
const response = await client.chat.completions.create({
    model: 'gpt-4o-mini',
    messages: [{ role: 'system', content: systemPrompt }],
    posthogDistinctId: distinctId,
    posthogProperties: {
        $ai_prompt_name: promptName,
        $ai_prompt_version: promptVersion,
    },
})

console.log(response.choices[0].message.content)
`}
        </CodeSnippet>
    )
}
