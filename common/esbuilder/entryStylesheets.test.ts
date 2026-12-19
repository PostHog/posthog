import { mergeEntryStylesheets, planEntryStylesheets } from './entryStylesheets.mjs'

const ROOT = '/repo/frontend'

type Metafile = {
    inputs: Record<string, { bytes: number; imports: Import[] }>
    outputs: Record<string, { entryPoint?: string; cssBundle?: string; inputs: Record<string, unknown> }>
}

function stubbedBundle(): Metafile {
    return {
        inputs: {
            'src/index.ts': { bytes: 10, imports: [] },
            'src/base.css': { bytes: 30, imports: [] },
            'src/lazy.css': { bytes: 30, imports: [] },
        },
        outputs: {
            'dist/index-AAAAAAAA.js': { entryPoint: 'src/index.ts', cssBundle: 'dist/index-STUBSTUB.css', inputs: {} },
            'dist/Lazy-BBBBBBBB.js': { entryPoint: 'src/Lazy.tsx', cssBundle: 'dist/Lazy-STUBSTUB.css', inputs: {} },
            'dist/chunk-CCCCCCCC.js': { inputs: {} },
            'dist/index-STUBSTUB.css': { inputs: { 'src/lazy.css': {}, 'src/base.css': {} } },
            'dist/index-STUBSTUB.css.map': { inputs: {} },
            'dist/Lazy-STUBSTUB.css': { inputs: { 'src/lazy.css': {} } },
            'dist/Lazy-STUBSTUB.css.map': { inputs: {} },
        },
    }
}

type Import = { path: string; kind: string; external?: boolean }

function stylesheetBuild(nestedImport?: Import): Metafile {
    return {
        inputs: {
            'entry-stylesheet:index': {
                bytes: 0,
                imports: [
                    { path: 'src/lazy.css', kind: 'import-rule' },
                    { path: 'src/base.css', kind: 'import-rule' },
                ],
            },
            'src/lazy.css': { bytes: 900, imports: [{ path: 'src/icon.png', kind: 'url-token' }] },
            'src/base.css': { bytes: 800, imports: nestedImport ? [nestedImport] : [] },
            'src/icon.png': { bytes: 70, imports: [] },
        },
        outputs: {
            'dist/index-REALREAL.css': {
                entryPoint: 'entry-stylesheet:index',
                inputs: { 'entry-stylesheet:index': {}, 'src/lazy.css': {}, 'src/base.css': {} },
            },
            'dist/index-REALREAL.css.map': { inputs: {} },
            'dist/assets/icon-DDDDDDDD.png': { inputs: { 'src/icon.png': {} } },
        },
    }
}

const plan = (metafile: Metafile): ReturnType<typeof planEntryStylesheets> =>
    planEntryStylesheets({ metafile, entryPoints: ['src/index.ts'], outdir: `${ROOT}/dist`, absWorkingDir: ROOT })

describe('entry stylesheets', () => {
    it('plans only the root entry stylesheet, with its files in the order of its stub', () => {
        const { stylesheets, stubFiles } = plan(stubbedBundle())

        expect([...stylesheets]).toEqual([
            ['index', { stub: 'dist/index-STUBSTUB.css', files: [`${ROOT}/src/lazy.css`, `${ROOT}/src/base.css`] }],
        ])
        expect(stubFiles).toHaveLength(4)
    })

    it('rewrites the metafile as if the bundle had built the real stylesheet', () => {
        const metafile = stubbedBundle()

        mergeEntryStylesheets(metafile, plan(metafile), stylesheetBuild())

        expect(Object.keys(metafile.outputs).sort()).toEqual([
            'dist/Lazy-BBBBBBBB.js',
            'dist/assets/icon-DDDDDDDD.png',
            'dist/chunk-CCCCCCCC.js',
            'dist/index-AAAAAAAA.js',
            'dist/index-REALREAL.css',
            'dist/index-REALREAL.css.map',
        ])
        expect(metafile.outputs['dist/index-AAAAAAAA.js'].cssBundle).toEqual('dist/index-REALREAL.css')
        expect(metafile.outputs['dist/Lazy-BBBBBBBB.js'].cssBundle).toBeUndefined()
        expect(metafile.outputs['dist/index-REALREAL.css']).toEqual({
            inputs: { 'src/lazy.css': {}, 'src/base.css': {} },
        })
        expect(Object.keys(metafile.inputs).sort()).toEqual([
            'src/base.css',
            'src/icon.png',
            'src/index.ts',
            'src/lazy.css',
        ])
        expect(metafile.inputs['src/lazy.css'].bytes).toEqual(900)
    })

    it('allows an external @import, which esbuild hoists the same way on both paths', () => {
        const metafile = stubbedBundle()
        const external = { path: 'https://fonts.example.com/inter.css', kind: 'import-rule', external: true }

        expect(() => mergeEntryStylesheets(metafile, plan(metafile), stylesheetBuild(external))).not.toThrow()
    })

    it('fails when a stylesheet imports another stylesheet', () => {
        const metafile = stubbedBundle()

        expect(() =>
            mergeEntryStylesheets(
                metafile,
                plan(metafile),
                stylesheetBuild({ path: 'src/theme.css', kind: 'import-rule' })
            )
        ).toThrow('src/base.css imports src/theme.css')
    })
})
