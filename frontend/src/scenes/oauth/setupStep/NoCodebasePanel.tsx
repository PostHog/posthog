import { useActions } from 'kea'

import { LemonButton } from 'lib/lemon-ui/LemonButton'

import { SITE_BUILDER_DOCS_URL } from '../setupOptions'
import { oauthConnectSetupStepLogic } from './oauthConnectSetupStepLogic'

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
