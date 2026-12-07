import '../styles/tailwind.css'

import { createRoot } from 'react-dom/client'

import { type LLMTraceData, LLMTraceView } from 'products/ai_observability/mcp/apps'

import { AppWrapper } from '../components/AppWrapper'

function LLMTraceApp(): JSX.Element {
    return (
        <AppWrapper<LLMTraceData> appName="PostHog AI Trace" fullWidthInFullscreen>
            {({ data, openLink, app }) => <LLMTraceView data={data!} openLink={openLink} app={app} />}
        </AppWrapper>
    )
}

const container = document.getElementById('root')
if (container) {
    createRoot(container).render(<LLMTraceApp />)
}
