// PROTOTYPE (throwaway). Variant B, "Split workspace": a persistent health and setup rail on the left, and an
// operational canvas of everything that sends on the right. With no data the rail becomes a 3-step checklist and
// the canvas previews the path picked in step 2.
import { useState } from 'react'

import { HealthRail } from './HealthRail'
import { OperationalCanvas } from './OperationalCanvas'
import { ReadinessRail, StarterPath } from './ReadinessRail'
import { SetupPreviewCanvas } from './SetupPreviewCanvas'

const LAYOUT = 'grid items-start gap-4 @min-[56rem]/main-content:grid-cols-[18rem_minmax(0,1fr)]'

export function VariantB({ empty }: { empty: boolean }): JSX.Element {
    const [path, setPath] = useState<StarterPath>('workflow')
    if (empty) {
        return (
            <div className={LAYOUT}>
                <ReadinessRail path={path} onPathChange={setPath} />
                <SetupPreviewCanvas path={path} />
            </div>
        )
    }
    return (
        <div className={LAYOUT}>
            <HealthRail />
            <OperationalCanvas />
        </div>
    )
}
