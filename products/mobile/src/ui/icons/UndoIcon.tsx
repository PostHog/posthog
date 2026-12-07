import type { ReactElement } from 'react'
import { Path } from 'react-native-svg'

import { StrokeIcon } from './StrokeIcon'
import type { IconProps } from './types'

export function UndoIcon({ size = 17, color, strokeWidth = 2.2 }: IconProps): ReactElement {
    return (
        <StrokeIcon size={size} color={color} strokeWidth={strokeWidth}>
            <Path d="M9 14 4 9l5-5" />
            <Path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11" />
        </StrokeIcon>
    )
}
