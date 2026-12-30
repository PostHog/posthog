import { rgb } from 'd3'

import { Tooltip } from 'lib/lemon-ui/Tooltip'
import { contrastRatio, gradateColor, mixHexColors } from 'lib/utils/colors'
import { cn } from 'lib/utils/css-classes'
import { humanFriendlyLargeNumber } from 'lib/utils/numbers'

interface HeatMapCellProps {
    values: HeatMapValues
    bg: string
    surfaceColor: string
    fontSize: number
    tooltip: string
    onClick?: () => void
}

export interface HeatMapValues {
    value: number
    maxValue: number
    minValue: number
}

export function CalendarHeatMapCell({
    values,
    bg,
    surfaceColor,
    fontSize,
    tooltip,
    onClick,
}: HeatMapCellProps): JSX.Element {
    const { backgroundColor, color } = getBackgroundAndTextColor({ values, backgroundColor: bg, surfaceColor })

    return (
        <Tooltip delayMs={100} title={tooltip}>
            <div
                className={cn('CalendarHeatMap__Cell', onClick ? 'cursor-pointer hover:bg-highlight' : '')}
                // eslint-disable-next-line react/forbid-dom-props
                style={{ fontSize, backgroundColor, color }}
                onClick={onClick}
            >
                {values.value == undefined ? '' : humanFriendlyLargeNumber(values.value)}
            </div>
        </Tooltip>
    )
}

export function getBackgroundAndTextColor({
    values,
    backgroundColor,
    surfaceColor,
}: {
    values: HeatMapValues
    backgroundColor: string
    surfaceColor: string
}): { backgroundColor: string; color: string } {
    const { value, minValue, maxValue } = values
    const minOpacity = 0.19
    let opacity: number
    if ((value <= minValue && value !== maxValue) || value === 0) {
        opacity = minOpacity
    } else if (value >= maxValue) {
        opacity = 1
    } else {
        const strength = Math.log1p(value - minValue) / Math.log1p(maxValue - minValue)
        opacity = minOpacity + (1 - minOpacity) * strength
    }

    const shade = gradateColor(backgroundColor, opacity)
    const fill = rgb(shade)
    const composite = mixHexColors(surfaceColor, fill.formatHex(), fill.opacity)

    return {
        backgroundColor: shade,
        color: contrastRatio(composite, '#fff') > contrastRatio(composite, '#000') ? '#fff' : '#000',
    }
}
