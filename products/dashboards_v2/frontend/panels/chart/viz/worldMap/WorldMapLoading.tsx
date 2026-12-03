import './WorldMapLoading.css'

import { Skeleton } from '@posthog/quill'

export function WorldMapLoading(): JSX.Element {
    return (
        <div className="WorldMapLoading" aria-busy="true">
            <Skeleton className="WorldMapLoading__map" />
        </div>
    )
}
