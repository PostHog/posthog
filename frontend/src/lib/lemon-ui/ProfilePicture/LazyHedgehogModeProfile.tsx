import { lazyWithRetry } from 'lib/utils/retryImport'

// The hedgehog renderer belongs to a higher frontend layer than ProfilePicture, so it loads on demand.
export const LazyHedgehogModeProfile = lazyWithRetry(() =>
    import('lib/components/HedgehogMode/HedgehogModeStatic').then((m) => ({ default: m.HedgehogModeProfile }))
)
