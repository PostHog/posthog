import { describe, expect, it } from 'vitest'

import { buildCliCatalog } from '@/cli/catalog/build'
import { loadCatalog } from '@/cli/catalog/load'
import { createApiToolLibrary } from '@/cli/library'

const TOOL = 'annotations-list'
const HOOKED_TOOL = 'delete-feature-flag'

const builtCatalogs = new Map<string | null, ReturnType<typeof buildCliCatalog>>()

// Building the catalog walks every tool, so build it once per argument.
// Each caller gets a copy, so the edits one test makes do not reach other tests.
function cliCatalog(build: string | null): ReturnType<typeof buildCliCatalog> {
    if (!builtCatalogs.has(build)) {
        builtCatalogs.set(build, buildCliCatalog(build))
    }
    return structuredClone(builtCatalogs.get(build)!)
}

function catalogWith(change: (entry: Record<string, any>) => void, name = TOOL): Record<string, any> {
    const catalog = cliCatalog('test-build') as Record<string, any>
    const entry = catalog.tools.find((tool: { name: string }) => tool.name === name)
    change(entry)
    return catalog
}

describe('CLI catalog loading', () => {
    it.each([
        ['an unknown field', (entry: any) => (entry.retries = 3), 'unknown field retries'],
        [
            'an unknown param location',
            (entry: any) => (entry.request.headers = [{ param: 'x', key: 'X' }]),
            'unknown field request.headers',
        ],
        [
            'an unknown post-processing step',
            (entry: any) => (entry.response.redact = ['email']),
            'unknown field response.redact',
        ],
        [
            'an unknown kind of query mapping',
            (entry: any) => (entry.request.query[0].location = 'cookie'),
            'unknown field request.query.0.location',
        ],
        [
            'a hook this build lacks',
            (entry: any) => entry.requires.push('hook:future/newHooks'),
            'needs hook:future/newHooks',
        ],
        ['a capability this build lacks', (entry: any) => entry.requires.push('streaming'), 'needs streaming'],
        [
            'a validator it does not list in requires',
            (entry: any) => entry.input.validators.push('validateCanvasStateValueContinuation'),
            'uses validator:validateCanvasStateValueContinuation without listing it in requires',
        ],
    ])('drops an entry with %s and reports why', (_name, change, reason) => {
        const loaded = loadCatalog(catalogWith(change))

        expect(loaded).toMatchObject({ ok: true, dropped: [{ name: TOOL, reason: expect.stringContaining(reason) }] })
        expect(loaded.ok && loaded.entries.map((entry) => entry.name)).not.toContain(TOOL)
    })

    it.each([
        [
            'a newer version of a hook',
            (entry: any) => (entry.requires = ['hook:featureFlags/conditionIdHooks@2']),
            'needs hook:featureFlags/conditionIdHooks@2',
        ],
        [
            'a hook without a version',
            (entry: any) => (entry.requires = ['hook:featureFlags/conditionIdHooks']),
            'needs hook:featureFlags/conditionIdHooks,',
        ],
        [
            'hooks it does not require',
            (entry: any) => (entry.requires = []),
            'uses hook:featureFlags/conditionIdHooks without listing it in requires',
        ],
    ])('drops an entry that needs %s', (_name, change, reason) => {
        const loaded = loadCatalog(catalogWith(change, HOOKED_TOOL))

        expect(loaded).toMatchObject({
            ok: true,
            dropped: [{ name: HOOKED_TOOL, reason: expect.stringContaining(reason) }],
        })
    })

    it('keeps an entry that needs the version of a hook this build has', () => {
        const entry = cliCatalog(null).tools.find((tool) => tool.name === HOOKED_TOOL)!

        expect(entry.requires).toEqual(['hook:featureFlags/conditionIdHooks@1'])
        expect(loadCatalog(catalogWith(() => {}, HOOKED_TOOL))).toMatchObject({ ok: true, dropped: [] })
    })

    it('leaves staff-only tools out of the public catalog, so hog keeps them built in', async () => {
        const names = cliCatalog(null).tools.map((tool) => tool.name)

        expect(names).not.toContain('managed-migrations-support-list')
        expect(names).toContain(TOOL)
        expect((await createApiToolLibrary({ catalog: cliCatalog(null) })).tools().map((tool) => tool.name)).toContain(
            'managed-migrations-support-list'
        )
    })

    it('ignores a catalog in another format version', () => {
        const loaded = loadCatalog({ ...cliCatalog(null), schemaVersion: 2 })

        expect(loaded).toEqual({ ok: false, reason: expect.stringContaining('format 2') })
    })

    it('never lets a catalog entry replace a hand-written tool', () => {
        const loaded = loadCatalog(
            catalogWith(() => {}),
            new Set([TOOL])
        )

        expect(loaded.ok && loaded.dropped).toEqual([{ name: TOOL, reason: 'another tool already has this name' }])
    })

    it('runs the downloaded definition of a tool, and the compiled-in one when its entry is dropped', async () => {
        const compiledSummary = (await createApiToolLibrary()).tools().find((tool) => tool.name === TOOL)!.summary
        const changed = catalogWith((entry) => (entry.definition.summary = 'Downloaded summary'))

        const downloaded = await createApiToolLibrary({ catalog: changed })
        expect(downloaded.tools().find((tool) => tool.name === TOOL)?.summary).toBe('Downloaded summary')
        expect(downloaded.catalog()).toMatchObject({ source: 'downloaded', build: 'test-build', dropped: [] })
        expect((await createApiToolLibrary()).tools().find((tool) => tool.name === TOOL)?.summary).toBe(compiledSummary)

        const broken = catalogWith((entry) => {
            entry.definition.summary = 'Downloaded summary'
            entry.response.redact = ['email']
        })
        const fallback = await createApiToolLibrary({ catalog: broken })
        expect(fallback.tools().find((tool) => tool.name === TOOL)?.summary).toBe(compiledSummary)
        expect(fallback.catalog().dropped).toEqual([
            { name: TOOL, reason: 'unknown field response.redact', builtIn: true },
        ])
    })

    it('runs the compiled-in tool when a kept entry has an input schema this build cannot read', async () => {
        const compiled = (await createApiToolLibrary()).tools().find((tool) => tool.name === TOOL)!
        const catalog = catalogWith((entry) => {
            entry.definition.summary = 'Downloaded summary'
            entry.inputSchema = { type: 'object', properties: { limit: { type: 'not-a-type' } } }
        })

        const library = await createApiToolLibrary({ catalog })

        expect(library.tools().find((tool) => tool.name === TOOL)).toEqual(compiled)
        expect(library.catalog()).toMatchObject({
            source: 'downloaded',
            dropped: [{ name: TOOL, reason: "its input schema can't be read by this hog", builtIn: true }],
        })
    })

    it('adds a tool the compiled-in catalog does not have', async () => {
        const catalog = catalogWith(() => {})
        const copy = structuredClone(catalog.tools.find((tool: { name: string }) => tool.name === TOOL))
        catalog.tools.push({ ...copy, name: 'annotations-list-next' })

        const library = await createApiToolLibrary({ catalog })

        expect(library.tools().map((tool) => tool.name)).toContain('annotations-list-next')
    })

    it('serves the compiled-in tools when the whole catalog is ignored', async () => {
        const library = await createApiToolLibrary({ catalog: { ...cliCatalog(null), schemaVersion: 99 } })

        expect(library.catalog()).toMatchObject({ source: 'bundled', rejected: expect.stringContaining('format 99') })
        expect(library.tools().length).toBe((await createApiToolLibrary()).tools().length)
    })
})
