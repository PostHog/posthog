import { useState, useSyncExternalStore } from 'react'

import type { DataFrame } from '../../../query/queryTypes'
import type { ContentPanel } from '../../core/panelSchema'
import type { ChartConfig } from '../chartSpec'
import { onShownFramesChange, shownFramesOf } from '../shownFrames'

/** The frames the chart last drew. They stay while an edited panel waits for its chart to draw again. */
export function useShownFrames(panel: ContentPanel<ChartConfig>): DataFrame[] | undefined {
    const drawn = useSyncExternalStore(onShownFramesChange, () => shownFramesOf(panel))
    const [last, setLast] = useState(drawn)
    if (drawn && drawn !== last) {
        setLast(drawn)
    }
    return drawn ?? last
}
