import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { PROMPT_SNIPPET_PREVIEW_LINES } from './constants'
import { PromptSnippetProps } from './types'

export function PromptExperimentAgentPromptSnippet({ flagKey, onCopy }: PromptSnippetProps): JSX.Element {
    return (
        <CodeSnippet
            language={Language.Text}
            wrap
            compact
            onCopy={onCopy}
            maxLinesWithoutExpansion={PROMPT_SNIPPET_PREVIEW_LINES}
        >
            {`Wire up a PostHog prompt experiment in this project.

Context
- A feature flag with key "${flagKey}" controls variant assignment for this experiment.
- Each variant's payload is JSON of shape { "prompt_name": string, "prompt_version": number }.
- The experiment's metric filters events on the $ai_prompt_name property — every LLM
  generation event MUST include $ai_prompt_name for the experiment to attribute it.

What to do
1. Detect the language and framework from existing project files. Use the PostHog SDK
   that matches (posthog-python, posthog-node, etc.). Check the existing package manifest
   before installing a new SDK.
2. Make sure POSTHOG_API_KEY, POSTHOG_PERSONAL_API_KEY, and the LLM provider's API key
   (e.g. OPENAI_API_KEY) are loaded from env. Add to .env / env example if missing,
   following the project's existing env conventions.
3. Find where the project makes LLM calls (route handler, service module, agent loop,
   background job — match the existing structure). For each LLM call, before invoking
   the model:
   a) Evaluate the feature flag "${flagKey}" for the current user, and make sure the
      evaluation call also emits the $feature_flag_called exposure event (e.g. via
      posthog.get_feature_flag_payload(..., send_feature_flag_events=True) in Python or
      posthog.getFeatureFlagResult(...) in Node — without this event the experiment
      metric has nothing to join the $ai_generation events against and the results
      page stays blank).
   b) Read the variant's payload from the evaluation result. Parse JSON if it returns
      a string. Extract prompt_name and prompt_version.
   c) Use PostHog's prompt management API to fetch the prompt by name + version, then
      compile it. Pass the compiled prompt as the system message.
   d) Wrap the LLM client with PostHog's AI tracing wrapper (e.g. @posthog/ai for
      Node, posthog.ai for Python) so $ai_generation events are auto-emitted with
      cost, latency, and tokens.
   e) Pass posthog_distinct_id / posthogDistinctId and attach event properties:
      $ai_prompt_name = prompt_name and $ai_prompt_version = prompt_version. The
      $ai_prompt_name property is REQUIRED — this is how the experiment metric
      attributes events to this prompt.
4. Do NOT also call posthog.capture('$ai_generation', ...) — the wrapper already emits
   it. Double-capturing inflates metrics.

Constraints
- Follow conventions already established in this project (framework, config layout,
  testing patterns, error handling). Don't introduce new frameworks or invent config.
- Verify SDK names and method signatures against the docs below before generating code;
  the SDK surface evolves.

Reference docs
- AI observability overview:     https://posthog.com/docs/ai-observability
- Prompt management:             https://posthog.com/docs/prompt-management
- Feature flag payloads:         https://posthog.com/docs/feature-flags/payloads
- Experiments:                   https://posthog.com/docs/experiments
- PostHog AI wrappers (OpenAI, Anthropic, Gemini): https://posthog.com/docs/ai-engineering
`}
        </CodeSnippet>
    )
}
