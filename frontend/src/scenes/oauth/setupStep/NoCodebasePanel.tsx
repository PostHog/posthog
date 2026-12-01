import { useActions } from 'kea'

import { LemonButton } from 'lib/lemon-ui/LemonButton'

import { SITE_BUILDER_DOCS_URL, oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

export function NoCodebasePanel(): JSX.Element {
    const { siteBuilderDocsOpened } = useActions(oauthConnectSetupStepLogic)

    return (
        <div className="flex flex-col gap-3" data-attr="oauth-setup-step-panel-no_codebase">
            <div className="flex flex-col gap-1">
                <h3 className="text-base font-semibold m-0">Add PostHog to your website builder</h3>
                <p className="text-sm text-secondary m-0">
                    PostHog has guides for Webflow, WordPress, Framer, Shopify, Bubble, and other website builders.
                    Follow the guide for yours to add PostHog to your site.
                </p>
            </div>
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
        </div>
    )
}
