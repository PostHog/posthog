import { Suspense } from 'react'

import { lazyWithRetry } from 'lib/utils/retryImport'

import { HedgehogConfig, MinimalHedgehogConfig } from '~/types'

// The hedgehog renderer belongs to a higher frontend layer than ProfilePicture, so it loads on demand.
const HedgehogModeProfile = lazyWithRetry(() =>
    import('lib/components/HedgehogMode/HedgehogModeStatic').then((m) => ({ default: m.HedgehogModeProfile }))
)

export function ProfileHedgehog({ config }: { config: HedgehogConfig | MinimalHedgehogConfig }): JSX.Element {
    return (
        <Suspense fallback={null}>
            <HedgehogModeProfile config={config} size="100%" />
        </Suspense>
    )
}
