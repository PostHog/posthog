import type { ResizerLogicProps } from 'lib/lemon-ui/Resizer/resizerLogic'

// The trace drawer swaps in place with the error, tool and person drawers, so they share one stored width or a resize makes the swap jump. The key is the trace drawer's, so widths people already set carry over.
const SWAPPING_DRAWER_RESIZER_KEY = 'trace-drawer'

export function swappingDrawerResizerProps(containerRef: React.RefObject<HTMLDivElement>): ResizerLogicProps {
    return {
        containerRef,
        logicKey: SWAPPING_DRAWER_RESIZER_KEY,
        placement: 'left',
        persistent: true,
        minSize: 480,
    }
}
