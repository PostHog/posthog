// PROTOTYPE (throwaway): how to send the first email or push from code or from an agent.
import { useState } from 'react'

import { LemonSegmentedButton } from '@posthog/lemon-ui'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { MCP_PROMPT, MCP_PUSH_PROMPT, NODE_SNIPPET, PYTHON_SNIPPET } from '../prototypeData'

type Tab = 'agent' | 'push' | 'node' | 'python'

export function SendFromCodePanel(): JSX.Element {
    const [tab, setTab] = useState<Tab>('agent')
    return (
        <div className="flex flex-col gap-2">
            <LemonSegmentedButton<Tab>
                size="xsmall"
                value={tab}
                onChange={setTab}
                options={[
                    { value: 'agent', label: 'Email via MCP' },
                    { value: 'push', label: 'Push via MCP' },
                    { value: 'node', label: 'Node' },
                    { value: 'python', label: 'Python' },
                ]}
            />
            {tab === 'agent' || tab === 'push' ? (
                <>
                    <p className="m-0 text-xs text-secondary">
                        Paste this prompt into your coding agent. It uses the PostHog MCP.
                    </p>
                    <CodeSnippet language={Language.Text} wrap thing="prompt">
                        {tab === 'push' ? MCP_PUSH_PROMPT : MCP_PROMPT}
                    </CodeSnippet>
                </>
            ) : (
                <CodeSnippet language={tab === 'node' ? Language.JavaScript : Language.Python} thing="snippet">
                    {tab === 'node' ? NODE_SNIPPET : PYTHON_SNIPPET}
                </CodeSnippet>
            )}
        </div>
    )
}
