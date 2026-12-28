import '~/styles'

import './buffer-polyfill'

import { Suspense, lazy } from 'react'
import { createRoot, type Root } from 'react-dom/client'

import { captureLoginRouteRestore, markBootPhase } from 'lib/utils/bootTiming'
import { applyDeferredAppContext, watchEarlyUserContextReads } from 'lib/utils/deferredAppContext'
import { retryBootImport } from 'lib/utils/retryImport'

import { TodayBootFallback } from '~/layout/today/skeleton/TodayBootFallback'

import { RootErrorBoundary } from './RootErrorBoundary'
import { ChunkLoadErrorBoundary } from './scenes/ChunkLoadErrorBoundary'

markBootPhase('entry', { deferred_app_context: !!window.POSTHOG_APP_CONTEXT_REQUEST })
watchEarlyUserContextReads()

type AppModules = [typeof import('scenes/App'), typeof import('scenes/bootApp')]

let appModulesPromise: Promise<AppModules> | undefined

function loadAppModules(): Promise<AppModules> {
    // The user's data can arrive after these modules load, so they must not read it at load time.
    // scenes/bootModules.test.ts checks this.
    return (appModulesPromise ??= Promise.all([
        retryBootImport(() => import('scenes/App')),
        retryBootImport(() => import('scenes/bootApp')),
    ]).then((modules) => {
        // Marked here, not in the lazy() factory: React calls the factory only after the CSS gate in boot().
        markBootPhase('app_modules_loaded')
        return modules
    }))
}

// Lazy-load App so the entry chunk stays minimal: the entire transitive dependency
// graph (kea, posthog-js, scene logic, UI components) is only fetched when it renders.
// bootApp() runs the remaining one-time boot side effects (posthog-js, kea) after the
// chunks load and before <App /> first renders.
// It lives in its own module so scenes/App keeps component-only exports and stays a
// React Fast Refresh boundary.
// boot() also starts the module imports while CSS loads; runtime initialization stays behind the render gate.
const App = lazy(() =>
    Promise.all([loadAppModules(), applyDeferredAppContext()]).then(([[appModule, bootModule]]) => {
        bootModule.bootApp()
        if (loginPageShow) {
            void captureLoginRouteRestore(loginPageShow).catch(() => {})
        }
        markBootPhase('app_booted')
        return { default: appModule.App }
    })
)

declare global {
    interface Window {
        __posthogAppRoot?: Root
    }
}

function getAppRoot(): Root | null {
    const rootElement = document.getElementById('root')
    if (!rootElement) {
        console.error('Attempted, but could not render PostHog app because <div id="root" /> is not found.')
        return null
    }
    // Vite 8 can serve this entry module twice after an HMR invalidation reaches it (the script
    // tag's bare URL plus a timestamped copy), and a second createRoot on an already-rooted
    // container crashes React. Reuse one root so a repeat execution re-renders instead.
    return (window.__posthogAppRoot ??= createRoot(rootElement))
}

function renderApp(): void {
    getAppRoot()?.render(
        <RootErrorBoundary>
            {/* Auto-reloads once on a chunk-load failure (stale deploy). Repeated or non-chunk
                errors bubble to RootErrorBoundary, which reports them and shows the failure UI. */}
            <ChunkLoadErrorBoundary>
                <Suspense
                    fallback={
                        <TodayBootFallback
                            fallback={
                                <div className="Preloader" role="status" aria-label="Loading PostHog">
                                    <div className="Preloader__inner" />
                                </div>
                            }
                        />
                    }
                >
                    <App />
                </Suspense>
            </ChunkLoadErrorBoundary>
        </RootErrorBoundary>
    )
}

function renderStylesheetFailure(): void {
    getAppRoot()?.render(
        <div className="Preloader" role="alert">
            <div>
                PostHog failed to load its styles.{' '}
                <button onClick={() => window.location.reload()}>Reload the page</button> to try again.
            </div>
        </div>
    )
}

// The boot stylesheet is attached by the loader script in the HTML, and this entry can finish
// before the sheet arrives. Rendering then paints the app unstyled until the sheet lands, so wait
// for it, but only briefly: a stylesheet that is merely slow must not hold the app back, and the
// loader keeps working on it in the background.
const CSS_READY_TIMEOUT_MS = 5000
function whenBootStylesheetReady(cssReady: Promise<boolean> | undefined): Promise<boolean | null> {
    if (!cssReady) {
        return Promise.resolve(null)
    }
    return Promise.race([
        cssReady,
        new Promise<null>((resolve) => setTimeout(() => resolve(null), CSS_READY_TIMEOUT_MS)),
    ])
}

let loginPageShow: Promise<boolean | null> | undefined

function restoreLoginRoute(): void {
    // WebKit can show a project URL on the signed-out login document. Its import map cannot load project scenes.
    if (
        window.POSTHOG_APP_CONTEXT?.anonymous &&
        window.location.pathname.startsWith('/project/') &&
        document.querySelector('link[rel="canonical"][href$="/login"]')
    ) {
        // A late entry can miss pageshow. A back_forward navigation alone doesn't prove a cache hit.
        loginPageShow = new Promise((resolve) => {
            if (document.readyState === 'complete') {
                resolve(null)
            } else {
                window.addEventListener('pageshow', (event) => resolve(event.persisted), { once: true })
            }
        })
        const { pathname, search, hash } = window.location
        window.history.replaceState(
            window.history.state,
            '',
            `/login?next=${encodeURIComponent(pathname + search)}${hash}`
        )
    }
}

function boot(): void {
    restoreLoginRoute()
    // Observe early failures until React mounts its boundaries, without replacing the rejected promise.
    void loadAppModules().catch(() => {})
    const cssReady = window.ESBUILD_CSS_READY
    // `false` means the loader ran out of stylesheet URLs, so every one of them failed. The app has
    // no styles of its own, so it would paint raw markup at natural size. Offer a reload instead.
    // A stalled attempt can hold the loader well past the render gate below, so this replaces the
    // app whenever the verdict arrives, not only when it beats the gate.
    void cssReady?.then((applied) => {
        if (!applied) {
            renderStylesheetFailure()
        }
    })
    void whenBootStylesheetReady(cssReady).then((applied) => {
        // `null` is the gate expiring on a sheet that is only slow. The loader keeps working on it
        // in the background, so render now rather than hold the app back.
        if (applied !== false) {
            markBootPhase('css_ready')
            renderApp()
        }
    })
}

// Render react only when DOM has loaded - javascript might be cached and loaded before the page is ready.
if (document.readyState !== 'loading') {
    boot()
} else {
    document.addEventListener('DOMContentLoaded', boot)
}
