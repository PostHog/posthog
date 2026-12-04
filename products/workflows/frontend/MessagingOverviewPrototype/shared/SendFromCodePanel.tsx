// PROTOTYPE (throwaway): how to send the first transactional email from code or from an agent.
import { useState } from 'react'

import { LemonSegmentedButton } from '@posthog/lemon-ui'

import { CodeSnippet, Language } from 'lib/components/CodeSnippet'

import { MCP_PROMPT, NODE_SNIPPET, PYTHON_SNIPPET } from '../prototypeData'

type Tab = 'agent' | 'node' | 'python'

export function SendFromCodePanel(): JSX.Element {
    const [tab, setTab] = useState<Tab>('agent')
    return (
        <div className="flex flex-col gap-2">
            <LemonSegmentedButton<Tab>
                size="xsmall"
                value={tab}
                onChange={setTab}
                options={[
                    { value: 'agent', label: 'Claude Code / MCP' },
                    { value: 'node', label: 'Node' },
                    { value: 'python', label: 'Python' },
                ]}
            />
            {tab === 'agent' ? (
                <>
                    <p className="m-0 text-xs text-secondary">
                        Paste this prompt into your coding agent. It uses the PostHog MCP.
                    </p>
                    <CodeSnippet language={Language.Text} wrap thing="prompt">
                        {MCP_PROMPT}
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
