import fs from 'node:fs'
import path from 'node:path'

/**
 * The scenes a logged-out page can show: the scenes with `onlyUnauthenticated` or
 * `allowUnauthenticated` in scenes/scenes.ts that have a loader. The stable chunk build puts only
 * these scenes' chunks into the import map of a logged-out page. bin/loggedOutScenes.test.ts fails
 * when this list and scenes/scenes.ts disagree.
 */
export const LOGGED_OUT_SCENES = [
    'AgenticAccountMismatch',
    'AgenticAuthorize',
    'CodeCanvasLink',
    'CodeChannelLink',
    'CodeLoopLink',
    'CodeTaskLink',
    'InviteSignup',
    'Login',
    'Login2FA',
    'OAuthAuthorize',
    'OAuthDeviceAuthorize',
    'OrganizationCreationConfirm',
    'PasswordReset',
    'PasswordResetComplete',
    'PreflightCheck',
    'Signup',
    'TwoFactorReset',
    'Unsubscribe',
    'VercelConnect',
    'VerifyEmail',
]

// The files that map a scene to its loader, as `[Scene.Name]: () => import('…')` or `Name: () => import('…')`.
const SCENE_REGISTRIES = ['src/scenes/appScenes.ts', 'src/productScenes.tsx']
const SCENE_KEY = String.raw`(?:\[Scene\.(?<enumName>\w+)\]|(?<keyQuote>["']?)(?<key>\w+)\k<keyQuote>):\s*`
const DYNAMIC_IMPORT = String.raw`import\(\s*(?<quote>["'])(?<specifier>[^"']+)\k<quote>\s*\)`
const SCENE_LOADER = new RegExp(String.raw`${SCENE_KEY}\(\)\s*=>\s*${DYNAMIC_IMPORT}`, 'g')
const SCENE_LOADER_HELPER = new RegExp(String.raw`${SCENE_KEY}(?<helper>[A-Za-z_$][\w$]*)\s*[,}]`, 'g')

const sceneName = ({ groups }) => groups.enumName ?? groups.key

/**
 * `[scene, import specifier]` for each loader in a registry's source. A loader this cannot read
 * throws, because a scene missed here lands in the logged-out import map.
 */
export function sceneLoaders(source, registry) {
    const loaders = [...source.matchAll(SCENE_LOADER)].map((match) => [sceneName(match), match.groups.specifier])
    const importCount = source.match(/import\(/g)?.length ?? 0
    if (loaders.length !== importCount) {
        throw new Error(`stable chunks: read ${loaders.length} of ${importCount} scene loaders in ${registry}`)
    }
    return loaders
}

/** `[scene, module specifier]` for each loader passed by name, as `[Scene.Name]: importName`. */
export function sceneLoaderHelpers(source, registry) {
    return [...source.matchAll(SCENE_LOADER_HELPER)].map((match) => {
        const { helper } = match.groups
        const helperImport = new RegExp(`import\\s*\\{[^}]*\\b${helper}\\b[^}]*\\}\\s*from\\s*(["'])([^"']+)\\1`)
        const specifier = source.match(helperImport)?.[2]
        if (!specifier) {
            throw new Error(`stable chunks: cannot find the module of the scene loader '${helper}' in ${registry}`)
        }
        return [sceneName(match), specifier]
    })
}

/** Every `import('…')` specifier in a source. An import this cannot read throws, like an unread scene loader. */
export function dynamicImports(source, file) {
    const specifiers = [...source.matchAll(new RegExp(DYNAMIC_IMPORT, 'g'))].map((match) => match.groups.specifier)
    const importCount = source.match(/import\(/g)?.length ?? 0
    if (specifiers.length !== importCount) {
        throw new Error(`stable chunks: read ${specifiers.length} of ${importCount} dynamic imports in ${file}`)
    }
    return specifiers
}

/** A module path relative to the frontend directory, without its extension or a trailing `/index`. */
export function moduleKey(modulePath) {
    return path.posix
        .normalize(modulePath)
        .replace(/\.[cm]?[jt]sx?$/, '')
        .replace(/\/index$/, '')
}

// The tsconfig.json path aliases that scene loaders use, relative to the frontend directory.
const PATH_ALIASES = { 'products/': '../products/', 'scenes/': 'src/scenes/', 'lib/': 'src/lib/', '~/': 'src/' }

function resolveLoader(registry, specifier) {
    if (specifier.startsWith('.')) {
        return path.posix.join(path.posix.dirname(registry), specifier)
    }
    const alias = Object.keys(PATH_ALIASES).find((prefix) => specifier.startsWith(prefix))
    if (!alias) {
        throw new Error(`stable chunks: cannot resolve the scene loader '${specifier}' in ${registry}`)
    }
    return PATH_ALIASES[alias] + specifier.slice(alias.length)
}

function resolveModuleFile(frontendDir, modulePath) {
    const file = ['.ts', '.tsx', '/index.ts', '/index.tsx']
        .map((extension) => `${modulePath}${extension}`)
        .find((candidate) => fs.existsSync(path.resolve(frontendDir, candidate)))
    if (!file) {
        throw new Error(`stable chunks: no source file for the scene loader module ${modulePath}`)
    }
    return file
}

// Resolving against the frontend directory folds paths that leave and re-enter it, such as ../../frontend/src/.
function frontendModuleKey(frontendDir, modulePath) {
    const relativePath = path.relative(frontendDir, path.resolve(frontendDir, modulePath))
    return moduleKey(relativePath.split(path.sep).join('/'))
}

/** Scene name -> module keys of its loader, for every scene with a loader. A helper loader yields each module it imports. */
export function sceneModules(frontendDir) {
    const modules = new Map()
    for (const registry of SCENE_REGISTRIES) {
        const source = fs.readFileSync(path.resolve(frontendDir, registry), 'utf8')
        for (const [scene, specifier] of sceneLoaders(source, registry)) {
            modules.set(scene, [frontendModuleKey(frontendDir, resolveLoader(registry, specifier))])
        }
        for (const [scene, specifier] of sceneLoaderHelpers(source, registry)) {
            const helperFile = resolveModuleFile(frontendDir, resolveLoader(registry, specifier))
            const helperSource = fs.readFileSync(path.resolve(frontendDir, helperFile), 'utf8')
            const imported = dynamicImports(helperSource, helperFile).map((dynamicSpecifier) =>
                frontendModuleKey(frontendDir, resolveLoader(helperFile, dynamicSpecifier))
            )
            if (imported.length === 0) {
                throw new Error(`stable chunks: the scene loader module ${helperFile} imports no scene`)
            }
            modules.set(scene, [...new Set(imported)])
        }
    }
    return modules
}
