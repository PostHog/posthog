import { useActions } from 'kea'

import { LemonButton } from 'lib/lemon-ui/LemonButton'

import { oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

// Lists the website builders and other services PostHog has install guides for.
const SITE_BUILDER_DOCS_URL = 'https://posthog.com/docs/services'

export function NoCodebasePanel(): JSX.Element {
    const { siteBuilderDocsOpened } = useActions(oauthConnectSetupStepLogic)

    return (
        <LemonButton
            type="secondary"
            className="self-start"
            to={SITE_BUILDER_DOCS_URL}
            targetBlank
            onClick={() => siteBuilderDocsOpened()}
            data-attr="oauth-setup-step-site-builder-docs"
        >
            Open the website builder guides
        </LemonButton>
    )
}
