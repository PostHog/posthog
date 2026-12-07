import { ResizerLogicProps } from 'lib/lemon-ui/Resizer/resizerLogic'

import { TodayResizeGrip } from './TodayResizeGrip'

/**
 * A resize grip on a popup's end edge, which `resizerLogic` drags and keeps. Pass it as the popup's
 * `popupSibling`, so the popup's overflow does not clip it. Double-clicking resets the size.
 */
export function TodayPopupResizeHandle({ resizerProps }: { resizerProps: ResizerLogicProps }): JSX.Element {
    return (
        <TodayResizeGrip
            resizerProps={resizerProps}
            tooltipSide="inline-end"
            tooltipDelay={0}
            aria-label="Resize menu"
            data-attr="today-popup-resize"
            placement="end-border"
        />
    )
}
