import { useEffect, useState } from 'react'

import type { DataFrame } from '../../../query/queryTypes'
import type { ContentPanel } from '../../core/panelSchema'
import { shownFramesOf } from '../ChartPanel'
import type { ChartConfig } from '../chartSpec'

/** The frames the chart last drew. They stay while an edited panel waits for its chart to draw again. */
export function useShownFrames(panel: ContentPanel<ChartConfig>): DataFrame[] | undefined {
    const [frames, setFrames] = useState(() => shownFramesOf(panel))
    useEffect(() => {
        const drawn = shownFramesOf(panel)
        if (drawn) {
            setFrames(drawn)
        }
    }, [panel])
    return shownFramesOf(panel) ?? frames
}
