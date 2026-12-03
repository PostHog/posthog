import { createHash } from 'node:crypto'
import path from 'node:path'

/**
 * Entry-only stylesheets for split builds.
 *
 * With `splitting`, esbuild gives every entry point a stylesheet with all the CSS it reaches, and every
 * lazily imported module is an entry point. A split app build then writes hundreds of overlapping
 * stylesheets and their source maps, many times the size of the JS, and only the stylesheets of the
 * root entries are served.
 *
 * So the bundle is built with `stubStylesheetsPlugin`, which keeps the module graph and the CSS order
 * but holds no real CSS. A second, CSS-only build then builds each root entry's stylesheet from the
 * plan of `planEntryStylesheets`, and `mergeEntryStylesheets` rewrites the bundle's metafile as if the
 * bundle had built the real CSS itself.
 *
 * The stub stylesheet of a root entry lists its files in the order esbuild gives them, which is the
 * order of the JS imports. One `@import` per file in that order makes esbuild produce the same CSS
 * while no stylesheet imports another one. `mergeEntryStylesheets` fails the build if one does.
 *
 * This module does not import esbuild, so that the tests can load it under jsdom.
 */

export const ENTRY_STYLESHEET_NAMESPACE = 'entry-stylesheet'

const STYLESHEET = /\.(s[ac]ss|css|less)$/
const isStylesheetOutput = (file) => file.endsWith('.css') || file.endsWith('.css.map')
const entryStylesheetPath = (name) => `${ENTRY_STYLESHEET_NAMESPACE}:${name}`

export function stubStylesheetsPlugin() {
    return {
        name: 'stub-stylesheets',
        setup(build) {
            build.onLoad({ filter: STYLESHEET, namespace: 'file' }, (args) => ({
                // The rule is different for each file, so the minifier cannot merge two stubs and drop a file from the bundle.
                contents: `:root{--stub-${createHash('sha1').update(args.path).digest('hex').slice(0, 16)}:0}`,
                loader: 'css',
            }))
        },
    }
}

/**
 * Plans the stylesheet of each root entry that has one. Returns the stub stylesheets to delete, and
 * per stylesheet name (its path in `outdir` without the hash) the stub it replaces and its source
 * files in order, as absolute paths.
 */
export function planEntryStylesheets({ metafile, entryPoints, outdir, absWorkingDir }) {
    const rootEntries = new Set(Array.isArray(entryPoints) ? entryPoints : Object.values(entryPoints))
    const stylesheets = new Map()
    for (const [file, output] of Object.entries(metafile.outputs)) {
        if (file.endsWith('.js') && rootEntries.has(output.entryPoint) && output.cssBundle) {
            const name = path
                .relative(outdir, path.resolve(absWorkingDir, output.cssBundle))
                .replace(/(-[^./-]+)?\.css$/, '')
            const files = Object.keys(metafile.outputs[output.cssBundle].inputs).map((input) =>
                path.resolve(absWorkingDir, input)
            )
            stylesheets.set(name, { stub: output.cssBundle, files })
        }
    }
    return { stylesheets, stubFiles: Object.keys(metafile.outputs).filter(isStylesheetOutput) }
}

/** The esbuild `entryPoints` and plugin that build the planned stylesheets. */
export function entryStylesheetsBuild({ stylesheets }, absWorkingDir) {
    const prefix = `${ENTRY_STYLESHEET_NAMESPACE}:`
    return {
        entryPoints: Object.fromEntries([...stylesheets.keys()].map((name) => [name, entryStylesheetPath(name)])),
        plugin: {
            name: 'entry-stylesheets',
            setup(build) {
                build.onResolve({ filter: new RegExp(`^${prefix}`) }, (args) => ({
                    path: args.path.slice(prefix.length),
                    namespace: ENTRY_STYLESHEET_NAMESPACE,
                }))
                build.onLoad({ filter: /.*/, namespace: ENTRY_STYLESHEET_NAMESPACE }, (args) => ({
                    contents: stylesheets
                        .get(args.path)
                        .files.map((file) => `@import ${JSON.stringify(file)};`)
                        .join('\n'),
                    loader: 'css',
                    resolveDir: absWorkingDir,
                }))
            },
        },
    }
}

/**
 * Replaces the stub stylesheets in the bundle's `metafile` with the outputs and inputs of the CSS-only
 * build. Only the root entries keep a `cssBundle`, which names their real stylesheet.
 */
export function mergeEntryStylesheets(metafile, { stylesheets, stubFiles }, stylesheetMetafile) {
    for (const [file, input] of Object.entries(stylesheetMetafile.inputs)) {
        const nested = file.startsWith(`${ENTRY_STYLESHEET_NAMESPACE}:`)
            ? undefined
            : (input.imports || []).find((imported) => imported.kind === 'import-rule')
        if (nested) {
            throw new Error(
                `entry stylesheets: ${file} imports ${nested.path}. The entry-only stylesheet build keeps the CSS order only while every stylesheet is imported from JS.`
            )
        }
    }

    const realOfStub = new Map()
    for (const [file, output] of Object.entries(stylesheetMetafile.outputs)) {
        if (output.entryPoint && file.endsWith('.css')) {
            const name = output.entryPoint.slice(`${ENTRY_STYLESHEET_NAMESPACE}:`.length)
            realOfStub.set(stylesheets.get(name).stub, file)
            // A bundle's own stylesheets have no entry point in the metafile, and the build scripts rely on that.
            delete output.entryPoint
            delete output.inputs[entryStylesheetPath(name)]
        }
    }
    for (const file of stubFiles) {
        delete metafile.outputs[file]
    }
    for (const output of Object.values(metafile.outputs)) {
        if (output.cssBundle) {
            const real = realOfStub.get(output.cssBundle)
            if (real) {
                output.cssBundle = real
            } else {
                delete output.cssBundle
            }
        }
    }
    Object.assign(metafile.outputs, stylesheetMetafile.outputs)
    for (const [file, input] of Object.entries(stylesheetMetafile.inputs)) {
        if (!file.startsWith(`${ENTRY_STYLESHEET_NAMESPACE}:`)) {
            metafile.inputs[file] = input
        }
    }
}
