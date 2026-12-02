import { IconPreview } from 'lib/lemon-ui/icons'
import { LemonButton, LemonButtonWithoutSideActionProps } from 'lib/lemon-ui/LemonButton'
import { urls } from 'scenes/urls'

import { Node } from '~/queries/schema/schema-general'
import { withoutSceneTag } from '~/queries/utils'

export interface OpenEditorButtonProps extends LemonButtonWithoutSideActionProps {
    query: Node | null
}

export function OpenEditorButton({ query, ...props }: OpenEditorButtonProps): JSX.Element {
    return (
        <LemonButton
            data-attr="open-json-editor-button"
            type="secondary"
            // The scene tag says where a query is shown, and the new insight shows it in the insight scene.
            // A definition page's tag kept here would stop the backend from logging the insight's runs as usage.
            to={query ? urls.insightNew({ query: withoutSceneTag(query) }) : undefined}
            icon={<IconPreview />}
            tooltip="Open as a new insight"
            size="small"
            {...props}
        />
    )
}
