import { useActions } from 'kea'

import { LemonButton } from 'lib/lemon-ui/LemonButton'

import { SITE_BUILDER_DOCS_URL } from '../setupOptions'
import { oauthSetupTabLogic } from './oauthSetupTabLogic'

export function SetupTabDocsPanel(): JSX.Element {
    const { siteBuilderDocsOpened } = useActions(oauthSetupTabLogic)

    return (
        <LemonButton
            type="secondary"
            className="self-start"
            to={SITE_BUILDER_DOCS_URL}
            targetBlank
            // Link skips onClick for a modified click, and a middle click fires only onAuxClick.
            onClickCapture={() => siteBuilderDocsOpened()}
            onAuxClick={(event) => event.button === 1 && siteBuilderDocsOpened()}
            data-attr="oauth-setup-tab-site-builder-docs"
        >
            Open the website builder guides
        </LemonButton>
    )
}
