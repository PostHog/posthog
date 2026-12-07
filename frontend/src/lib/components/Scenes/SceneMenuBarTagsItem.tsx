import { IconBlank } from 'lib/lemon-ui/icons'

import { SceneMenuBarItem } from '~/layout/scenes/components/SceneMenuBar'

const SHOWN_TAGS = 3

function tagsSummary(tags: string[]): string {
    if (tags.length === 0) {
        return 'No tags'
    }
    const shown = tags.slice(0, SHOWN_TAGS).join(', ')
    const more = tags.length - SHOWN_TAGS
    return more > 0 ? `${shown} and ${more} more` : shown
}

/**
 * The Metadata menu's tags row. A menu swallows typing, so the row opens `SceneTagsDialog` to edit them and
 * lists the current tags on its second line.
 */
export function SceneMenuBarTagsItem({
    tags = [],
    onClick,
    dataAttrKey,
}: {
    tags?: string[]
    onClick: () => void
    dataAttrKey: string
}): JSX.Element {
    return (
        <SceneMenuBarItem
            opensFloatingUi
            description={tagsSummary(tags)}
            onClick={onClick}
            data-attr={`${dataAttrKey}-menubar-tags`}
        >
            {/* No tag icon exists in the set, and the blank keeps the label in line with the rows that have icons. */}
            <IconBlank />
            Tags
        </SceneMenuBarItem>
    )
}
