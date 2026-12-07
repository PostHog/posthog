import '../styles/tailwind.css'

import { createRoot } from 'react-dom/client'

import { type LLMSessionData, LLMSessionView } from 'products/ai_observability/mcp/apps'

import { AppWrapper } from '../components/AppWrapper'

function LLMSessionApp(): JSX.Element {
    return (
        <AppWrapper<LLMSessionData> appName="PostHog AI Session" fullWidthInFullscreen>
            {({ data, openLink, app }) => <LLMSessionView data={data!} openLink={openLink} app={app} />}
        </AppWrapper>
    )
}

const container = document.getElementById('root')
if (container) {
    createRoot(container).render(<LLMSessionApp />)
}
