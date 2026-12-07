import './DescriptionIcon.css'

import { IconInfo } from '@posthog/icons'

import { TapTooltip } from './TapTooltip'
import { DESCRIPTION_ICON_CLASS } from './tileParts'

/** The info icon next to a tile's or a section's title, which opens the description. */
export function DescriptionIcon({ description }: { description: string }): JSX.Element {
    return (
        <TapTooltip text={description} markdown className={DESCRIPTION_ICON_CLASS}>
            <IconInfo />
        </TapTooltip>
    )
}
