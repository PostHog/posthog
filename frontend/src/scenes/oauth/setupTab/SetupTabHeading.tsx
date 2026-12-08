import { useValues } from 'kea'

import * as deskWizardPng from '@posthog/brand/hoggies/png/desk-wizard'
import * as handClaspPng from '@posthog/brand/hoggies/png/hand-clasp'

import { pngHoggie } from 'lib/brand/hoggies'

import { oauthSetupTabLogic } from './oauthSetupTabLogic'

const HedgehogHandClasp = pngHoggie(handClaspPng)
const HedgehogDeskWizard = pngHoggie(deskWizardPng)

export function SetupTabHeading(): JSX.Element {
    const { appName, pullRequestFlowOpen } = useValues(oauthSetupTabLogic)

    const Hedgehog = pullRequestFlowOpen ? HedgehogDeskWizard : HedgehogHandClasp
    const title = pullRequestFlowOpen
        ? 'Open a pull request'
        : appName
          ? `${appName} is connected`
          : 'Add PostHog to your app'
    const detail = pullRequestFlowOpen
        ? 'The setup agent opens it for you.'
        : appName
          ? 'Next, add PostHog to your app.'
          : null

    return (
        <>
            <div
                aria-hidden
                className="flex size-24 shrink-0 items-center justify-center rounded-full bg-fill-highlight-50"
            >
                <Hedgehog className="size-21" loading="eager" />
            </div>
            <div className="flex flex-col items-center gap-1 text-center">
                <h1 className="m-0 text-lg font-semibold">{title}</h1>
                {detail && <p className="m-0 text-sm text-secondary text-pretty">{detail}</p>}
            </div>
        </>
    )
}
