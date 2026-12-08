import path from 'node:path'

import { appScenes } from 'scenes/appScenes'
import { preloadedScenes, sceneConfigurations } from 'scenes/scenes'
import { Scene } from 'scenes/sceneTypes'

import {
    LOGGED_OUT_SCENES,
    dynamicImports,
    sceneLoaderHelpers,
    sceneLoaders,
    sceneModules,
} from './loggedOutScenes.mjs'

describe('LOGGED_OUT_SCENES', () => {
    // A logged-out scene missing from the list has no import map entries for its chunks on the stable
    // chunk build, so its page reloads on the hashed build every time.
    it('lists every scene with a loader that a logged-out page can show', () => {
        const scenesWithLoaders = sceneModules(path.resolve(__dirname, '..'))
        const loggedOutScenes = Object.entries(sceneConfigurations)
            .filter(([, config]) => config.onlyUnauthenticated || config.allowUnauthenticated)
            .map(([scene]) => scene)
            .filter((scene) => !(scene in preloadedScenes))

        expect([...LOGGED_OUT_SCENES].sort()).toEqual(loggedOutScenes.sort())
        expect(LOGGED_OUT_SCENES.filter((scene) => !scenesWithLoaders.has(scene))).toEqual([])
    })

    // A loader the build cannot read keeps its scene's chunks, and all they import, in the logged-out import map.
    it('reads the loader of every scene that is not preloaded', () => {
        const scenesWithLoaders = sceneModules(path.resolve(__dirname, '..'))
        // The build reads `[Scene.Name]` keys by enum member name, and appScenes holds the enum values
        const readScenes = new Set<string>(
            [...scenesWithLoaders.keys()].map((name) => Scene[name as keyof typeof Scene] ?? name)
        )
        const lazyScenes = Object.keys(appScenes).filter((scene) => !(scene in preloadedScenes))

        expect(lazyScenes.filter((scene) => !readScenes.has(scene))).toEqual([])
    })

    // The build regenerates productScenes.tsx, and the formatter's quote style depends on which config it finds.
    it.each([
        ['single quotes', `{ Heatmaps: () => import('./HeatmapsScene'), [Scene.Login]: () => import('./Login') }`],
        ['double quotes', `{ Heatmaps: () => import("./HeatmapsScene"), [Scene.Login]: () => import("./Login") }`],
        ['quoted keys', `{ "Heatmaps": () => import("./HeatmapsScene"), [Scene.Login]: () =>\n import("./Login") }`],
    ])('reads scene loaders written with %s', (_, source) => {
        expect(sceneLoaders(source, 'registry.ts')).toEqual([
            ['Heatmaps', './HeatmapsScene'],
            ['Login', './Login'],
        ])
    })

    it('reads a scene loader passed by name from the module that the registry imports it from', () => {
        const source = `import { importHome } from 'scenes/home/importHome'\n{ [Scene.Home]: importHome, [Scene.Login]: () => import('./Login') }`

        expect(sceneLoaderHelpers(source, 'registry.ts')).toEqual([['Home', 'scenes/home/importHome']])
    })

    it.each([
        [
            'a scene loader',
            'registry.ts',
            (file: string) => sceneLoaders('{ Heatmaps: () => import(`./HeatmapsScene`) }', file),
        ],
        [
            'a helper import',
            'importHome.ts',
            (file: string) => dynamicImports("import('./AiFirstHome')\nimport(`./TodayHome`)", file),
        ],
    ])('fails on %s it cannot read', (_name, file, read) => {
        expect(() => read(file)).toThrow(file)
    })
})
