import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { PROMPT_SNIPPET_PREVIEW_LINES } from './constants'
import { PromptSnippetProps } from './types'

export function PromptExperimentPythonSnippet({ flagKey, onCopy }: PromptSnippetProps): JSX.Element {
    return (
        <CodeSnippet
            language={Language.Python}
            wrap
            compact
            onCopy={onCopy}
            maxLinesWithoutExpansion={PROMPT_SNIPPET_PREVIEW_LINES}
        >
            {`import json
import os

from posthog import Posthog
from posthog.ai.openai import OpenAI
from posthog.ai.prompts import Prompts

posthog = Posthog(
    os.environ["POSTHOG_API_KEY"],
    host="https://us.posthog.com",  # Replace with your PostHog host (e.g. https://eu.posthog.com for EU Cloud, or your self-hosted URL)
    personal_api_key=os.environ["POSTHOG_PERSONAL_API_KEY"],
)

distinct_id = "<your-user-id>"
flag_key = "${flagKey}"

# 1. Evaluate the flag and pull the variant payload — each variant carries its own
#    {"prompt_name", "prompt_version"} payload set when the experiment was created.
#    send_feature_flag_events=True emits the $feature_flag_called exposure event the
#    experiment metric joins against — without it the results page stays blank.
payload = posthog.get_feature_flag_payload(flag_key, distinct_id, send_feature_flag_events=True)
if not payload:
    raise RuntimeError(f"No payload set for flag {flag_key}; was this experiment created via /create_from_prompt/?")
if isinstance(payload, str):
    payload = json.loads(payload)

prompt_name = payload["prompt_name"]
prompt_version = int(payload["prompt_version"])

# 2. Fetch and compile the prompt
prompts = Prompts(posthog)
prompt = prompts.get(prompt_name, version=prompt_version)
system_prompt = prompts.compile(prompt, {})

# 3. Call the LLM — the wrapper auto-emits $ai_generation
client = OpenAI(api_key=os.environ["OPENAI_API_KEY"], posthog_client=posthog)
response = client.chat.completions.create(
    model="gpt-4o-mini",
    messages=[{"role": "system", "content": system_prompt}],
    posthog_distinct_id=distinct_id,
    posthog_properties={
        "$ai_prompt_name": prompt_name,
        "$ai_prompt_version": prompt_version,
    },
)

print(response.choices[0].message.content)
`}
        </CodeSnippet>
    )
}
