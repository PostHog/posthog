import { useEffect, useState } from 'react'

import type { DataFrame } from '../../../query/queryTypes'
import type { ContentPanel } from '../../core/panelSchema'
import { shownFramesOf } from '../ChartPanel'
import type { ChartConfig } from '../chartSpec'

/**
 * The frames the panel's chart last drew. An edit gives a new panel, which has no frames until its chart draws
 * again, so the frames from before the edit stay until then.
 */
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
