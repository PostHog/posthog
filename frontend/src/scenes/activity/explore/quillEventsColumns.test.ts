import fs from 'fs'
import path from 'path'
import { compile } from 'tailwindcss'

import { EventType } from '~/types'

import { eventsRowClassName } from './quillEventsColumns'

const TAILWIND_DIR = path.resolve(__dirname, '../../../../../common/tailwind')

function packageDir(id: string, base: string): string {
    for (let dir = base; ; dir = path.dirname(dir)) {
        const candidate = path.join(dir, 'node_modules', id)
        if (fs.existsSync(candidate)) {
            return candidate
        }
        if (dir === path.dirname(dir)) {
            throw new Error(`Cannot find ${id} from ${base}`)
        }
    }
}

function stylesheetPath(id: string, base: string): string {
    if (id.startsWith('.')) {
        return path.resolve(base, id)
    }
    const dir = packageDir(id, base)
    const { style } = JSON.parse(fs.readFileSync(path.join(dir, 'package.json'), 'utf8'))
    return path.join(dir, style ?? 'index.css')
}

// Builds the CSS that the app's own Tailwind entry produces for the given classes.
async function buildAppCss(classes: string[]): Promise<string> {
    const compiler = await compile(fs.readFileSync(path.join(TAILWIND_DIR, 'tailwind.css'), 'utf8'), {
        base: TAILWIND_DIR,
        loadStylesheet: async (id, base) => {
            const file = stylesheetPath(id, base)
            return { path: file, base: path.dirname(file), content: fs.readFileSync(file, 'utf8') }
        },
        loadModule: async (id, base) => {
            const file = id.startsWith('.') ? path.resolve(base, id) : require.resolve(id, { paths: [base] })
            return { path: file, base: path.dirname(file), module: require(file) }
        },
    })
    return compiler.build(classes)
}

describe('eventsRowClassName', () => {
    it('marks an exception row only with classes that the app Tailwind build generates', async () => {
        const exception = { event: '$exception' } as EventType
        const pageview = { event: '$pageview' } as EventType
        const exceptionClasses = eventsRowClassName({ result: [exception] }, 0).split(' ')
        const markerClasses = exceptionClasses.filter(
            (name) =>
                !eventsRowClassName({ result: [pageview] }, 0)
                    .split(' ')
                    .includes(name)
        )

        expect(markerClasses.length).toBeGreaterThan(0)
        const baseline = await buildAppCss([])
        for (const name of markerClasses) {
            expect({ name, generated: (await buildAppCss([name])) !== baseline }).toEqual({ name, generated: true })
        }
    })
})
