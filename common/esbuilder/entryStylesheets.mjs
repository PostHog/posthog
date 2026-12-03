import { createHash } from 'node:crypto'
import path from 'node:path'

/**
 * With `splitting`, esbuild writes a stylesheet for every lazy entry point, and only the root entries'
 * stylesheets are served. So split bundles load one-rule stubs, and a CSS-only build makes the root
 * stylesheets from the stubs' file order. That gives the same CSS only while no stylesheet `@import`s
 * another, which `mergeEntryStylesheets` checks. No esbuild import here, so jsdom tests can load it.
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

export function mergeEntryStylesheets(metafile, { stylesheets, stubFiles }, stylesheetMetafile) {
    for (const [file, input] of Object.entries(stylesheetMetafile.inputs)) {
        const nested = file.startsWith(`${ENTRY_STYLESHEET_NAMESPACE}:`)
            ? undefined
            : (input.imports || []).find((imported) => imported.kind === 'import-rule' && !imported.external)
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
