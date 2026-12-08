import react from '@vitejs/plugin-react'
import { resolve } from 'path'
import { defineConfig, type Plugin } from 'vite'

import { discoverApps } from './scripts/utils'
import { lazyEntryGlobal } from './src/ui-apps/lib/lazy-entry'

// Vite injects these values into each app bundle at build time.
// Set POSTHOG_UI_APPS_TOKEN to enable analytics in UI apps
const POSTHOG_UI_APPS_TOKEN = process.env.POSTHOG_UI_APPS_TOKEN || ''

// For local development, set to http://localhost:8010
const POSTHOG_MCP_APPS_ANALYTICS_BASE_URL = process.env.POSTHOG_MCP_APPS_ANALYTICS_BASE_URL || ''

const APPS_DIR = resolve(__dirname, 'src/ui-apps/apps')

const appName = process.env.UI_APP
const entryName = process.env.UI_APP_ENTRY

const BRAND_MODULE = /[\\/]@posthog[\\/]brand[\\/]dist[\\/].+\.mjs$/
const BRAND_ASSET_URL = /new URL\(((["'])\.\/[^"']+\2), import\.meta\.url\)\.href/g

// Rolldown's IIFE output turns import.meta into an empty object, so the brand package's
// `new URL("./hoggie.png", import.meta.url)` throws when the bundle loads. A plain asset import
// resolves against the script's own URL instead.
function brandAssetImports(): Plugin {
    return {
        name: 'posthog-brand-asset-imports',
        enforce: 'pre',
        transform(code, id) {
            if (!BRAND_MODULE.test(id) || !code.includes('import.meta')) {
                return null
            }
            const imports: string[] = []
            const rewritten = code.replace(BRAND_ASSET_URL, (_url, path: string) => {
                const binding = `__brandAsset${imports.length}`
                imports.push(`import ${binding} from ${path};`)
                return binding
            })
            if (rewritten.includes('import.meta')) {
                this.error(`${id} uses import.meta in a form the IIFE build can't load`)
            }
            return { code: `${imports.join('\n')}\n${rewritten}`, map: null }
        },
    }
}

const ALL_APPS = discoverApps()

/**
 * Vite config for building UI apps.
 *
 * Each app is built separately (via UI_APP env var) with inlineDynamicImports
 * to produce a single JS bundle, a CSS file and the image files it imports.
 * Output goes to public/ui-apps/{app}/ for Workers Static Assets to serve.
 *
 * Entry points are .tsx files directly — no HTML needed since the runtime
 * generates stub HTML that loads the built JS+CSS from static assets.
 *
 * Environment variables:
 * - POSTHOG_UI_APPS_TOKEN: PostHog API token for analytics (optional)
 * - POSTHOG_MCP_APPS_ANALYTICS_BASE_URL: PostHog base URL for analytics
 */
export default defineConfig({
    // The bundle runs on the host's page but loads from the static assets host, so image URLs must resolve
    // against the script's own URL, not the page's.
    base: './',
    // outDir is inside public/, which holds files for the static assets host itself, such as _headers.
    publicDir: false,
    plugins: [react(), brandAssetImports()],
    resolve: {
        alias: [
            { find: 'products', replacement: resolve(__dirname, '../../products') },
            { find: '@posthog/mcp-ui', replacement: resolve(__dirname, 'src/ui-apps/lib') },
            // Resolve Quill explicitly so files imported via the `products` alias
            // (which live outside this package's node_modules tree) can find it.
            // Match exact import (`@posthog/quill`) -> dist/index.js, but leave
            // subpath imports (`@posthog/quill/tokens.css`, etc.) to fall through
            // to the package's exports map.
            {
                find: /^@posthog\/quill$/,
                replacement: resolve(__dirname, '../../packages/quill/packages/quill/dist/index.js'),
            },
            // quill-charts is consumed as source (its package main is src/index.ts); resolve it
            // explicitly so files reached via the `products` alias — and the local chart wrappers —
            // can find it without a node_modules symlink.
            {
                find: /^@posthog\/quill-charts$/,
                replacement: resolve(__dirname, '../../packages/quill/packages/charts/src/index.ts'),
            },
            // lucide-react, react, and react-dom aren't reachable from files
            // resolved via the `products` alias (products/ isn't a dep of this
            // package), so pin them to this package's copies. react needs its
            // subpaths covered too: Vite 7 resolves the injected react/jsx-runtime
            // import relative to the importing file.
            { find: /^lucide-react$/, replacement: resolve(__dirname, 'node_modules/lucide-react') },
            { find: 'react', replacement: resolve(__dirname, 'node_modules/react') },
            { find: 'react-dom', replacement: resolve(__dirname, 'node_modules/react-dom') },
            { find: '@common', replacement: resolve(__dirname, '../../common') },
        ],
        // The hedgehog mode entry configures Pixi for @posthog/hedgehog-mode, so both must use one copy of pixi.js.
        dedupe: ['pixi.js'],
    },
    define: {
        __POSTHOG_UI_APPS_TOKEN__: JSON.stringify(POSTHOG_UI_APPS_TOKEN),
        __POSTHOG_MCP_APPS_ANALYTICS_BASE_URL__: JSON.stringify(POSTHOG_MCP_APPS_ANALYTICS_BASE_URL),
    },
    build: {
        outDir: 'public/ui-apps',
        emptyOutDir: false, // Handled by build script
        cssCodeSplit: false,
        chunkSizeWarningLimit: 1000, // Suppress warnings because each bundle includes React
        rollupOptions: {
            input: appName
                ? resolve(APPS_DIR, entryName ? `${appName}/${entryName}.tsx` : `${appName}.tsx`)
                : Object.fromEntries(ALL_APPS.map((name) => [name, resolve(APPS_DIR, `${name}.tsx`)])),
            // The app reads a lazy entry's exports from the global that its IIFE assigns them to.
            ...(entryName ? { preserveEntrySignatures: 'exports-only' as const } : {}),
            output: appName
                ? {
                      inlineDynamicImports: true,
                      // IIFE format avoids CORS issues when loading scripts cross-origin from sandboxed iframes
                      format: 'iife' as const,
                      // Predictable filenames so stub HTML can reference them without a manifest
                      entryFileNames: `${appName}/main.js`,
                      assetFileNames: (asset) =>
                          asset.names.some((name) => name.endsWith('.css'))
                              ? `${appName}/styles[extname]`
                              : `${appName}/[name]-[hash][extname]`,
                      ...(entryName
                          ? {
                                name: lazyEntryGlobal(entryName),
                                entryFileNames: `${appName}/${entryName}.js`,
                                // Libraries in a lazy entry request their assets by file name, so the names keep no hash.
                                assetFileNames: `${appName}/[name][extname]`,
                            }
                          : {}),
                  }
                : {}, // Multi-app fallback — uses hashed filenames, not compatible with buildAppStubHtml. Always use the build script (which sets UI_APP per app).
        },
    },
    logLevel: 'warn',
})
