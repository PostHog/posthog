import '../styles/tailwind.css'

import { createRoot } from 'react-dom/client'

import { TooltipProvider } from '@posthog/quill'

import { AppWrapper } from '../components/AppWrapper'
import { HomeErrorBoundary } from '../components/home/HomeErrorBoundary'
import { HomeUnavailable } from '../components/home/HomeUnavailable'
import { HomeView } from '../components/home/HomeView'
import { homeTracker } from '../components/home/track'
import type { HomeResult } from './home-data'

function HomeApp(): JSX.Element {
    return (
        <AppWrapper<HomeResult> appName="PostHog Home" layout="page">
            {({ data, app, openLink }) =>
                data?.state === 'unavailable' ? (
                    <HomeUnavailable openLink={openLink} />
                ) : data ? (
                    <HomeErrorBoundary track={homeTracker(data)}>
                        <TooltipProvider>
                            <HomeView initial={data} app={app} openLink={openLink} />
                        </TooltipProvider>
                    </HomeErrorBoundary>
                ) : null
            }
        </AppWrapper>
    )
}

const container = document.getElementById('root')
if (container) {
    createRoot(container).render(<HomeApp />)
}
