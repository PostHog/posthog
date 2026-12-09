import '../styles/tailwind.css'

import { createRoot } from 'react-dom/client'

import { AppWrapper } from '../components/AppWrapper'
import { CardErrorBoundary, GetStartedCard, trackerFor } from '../components/GetStartedCard'
import type { GetStartedCardData } from './get-started-card'

function GetStartedApp(): JSX.Element {
    return (
        <AppWrapper<GetStartedCardData> appName="PostHog Get Started">
            {({ data, app, openLink }) =>
                data ? (
                    <CardErrorBoundary track={trackerFor(data)}>
                        <GetStartedCard initial={data} app={app} openLink={openLink} />
                    </CardErrorBoundary>
                ) : null
            }
        </AppWrapper>
    )
}

const container = document.getElementById('root')
if (container) {
    createRoot(container).render(<GetStartedApp />)
}
