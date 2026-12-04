import { useState, useSyncExternalStore } from 'react'

import type { DataFrame } from '../../../query/queryTypes'
import type { ContentPanel } from '../../core/panelSchema'
import { hasNoValues } from '../ChartPanel'
import type { ChartConfig } from '../chartSpec'
import { onShownFramesChange, shownFramesOf } from '../shownFrames'

/** The frames the chart last drew, kept while an edited panel redraws. Undefined when it drew no values. */
export function useShownFrames(panel: ContentPanel<ChartConfig>): DataFrame[] | undefined {
    const drawn = useSyncExternalStore(onShownFramesChange, () => shownFramesOf(panel))
    const [last, setLast] = useState(drawn)
    if (drawn && drawn !== last) {
        setLast(drawn)
    }
    const frames = drawn ?? last
    return frames && !hasNoValues(frames) ? frames : undefined
}
