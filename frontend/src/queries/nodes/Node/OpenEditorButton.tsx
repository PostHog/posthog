import { IconPreview } from 'lib/lemon-ui/icons'
import { LemonButton, LemonButtonWithoutSideActionProps } from 'lib/lemon-ui/LemonButton'
import { urls } from 'scenes/urls'

import { Node } from '~/queries/schema/schema-general'
import { withoutQueryTags } from '~/queries/utils'

export interface OpenEditorButtonProps extends LemonButtonWithoutSideActionProps {
    query: Node | null
}

export function OpenEditorButton({ query, ...props }: OpenEditorButtonProps): JSX.Element {
    return (
        <LemonButton
            data-attr="open-json-editor-button"
            type="secondary"
            // Tags describe where a query is shown and what it is for. The new insight lives in the insight scene,
            // so a definition page's tags kept here would stop its runs counting as usage and misname them in logs.
            to={query ? urls.insightNew({ query: withoutQueryTags(query) }) : undefined}
            icon={<IconPreview />}
            tooltip="Open as a new insight"
            size="small"
            {...props}
        />
    )
}
