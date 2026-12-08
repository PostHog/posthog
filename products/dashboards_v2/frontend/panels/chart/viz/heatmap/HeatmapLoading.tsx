import './HeatmapLoading.css'

import { Skeleton } from '@posthog/quill'

const ROWS = 4
const COLUMNS = 12

export function HeatmapLoading(): JSX.Element {
    return (
        <div className="HeatmapLoading" aria-busy="true">
            {Array.from({ length: ROWS }, (_, row) => (
                <div key={row} className="HeatmapLoading__row">
                    {Array.from({ length: COLUMNS }, (_, column) => (
                        <Skeleton key={column} className="HeatmapLoading__cell" />
                    ))}
                </div>
            ))}
        </div>
    )
}
