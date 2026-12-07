import { lazyWithPreload } from 'lib/utils/retryImport'

// Few people who reach the consent page see the setup options on it, so their code loads apart from the consent screen.
export const LazyOAuthSetupTab = lazyWithPreload(() =>
    import('./OAuthSetupTab').then((module) => ({ default: module.OAuthSetupTab }))
)
