import { lazyWithPreload } from 'lib/utils/retryImport'

// Few people who reach the consent page get the step, so its code loads apart from the consent screen.
export const LazyOAuthConnectSetupStep = lazyWithPreload(() =>
    import('./OAuthConnectSetupStep').then((module) => ({ default: module.OAuthConnectSetupStep }))
)
