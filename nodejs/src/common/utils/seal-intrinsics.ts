export const SEALED_PROTOTYPES: readonly object[] = [
    Object.prototype,
    Array.prototype,
    Function.prototype,
    String.prototype,
    Number.prototype,
    Boolean.prototype,
    RegExp.prototype,
    Promise.prototype,
    Map.prototype,
    Set.prototype,
    Error.prototype,
    Symbol.prototype,
]

export const LOCKED_PROTOTYPE_METHODS: readonly (readonly [object, readonly PropertyKey[]])[] = [
    [
        Object.prototype,
        [
            'isPrototypeOf',
            'propertyIsEnumerable',
            '__defineGetter__',
            '__defineSetter__',
            '__lookupGetter__',
            '__lookupSetter__',
        ],
    ],
    [Function.prototype, ['call', 'apply', 'bind']],
    [
        Array.prototype,
        [
            'concat',
            'every',
            'filter',
            'find',
            'findIndex',
            'flat',
            'flatMap',
            'forEach',
            'includes',
            'indexOf',
            'join',
            'lastIndexOf',
            'map',
            'pop',
            'push',
            'reduce',
            'reduceRight',
            'reverse',
            'shift',
            'slice',
            'some',
            'sort',
            'splice',
            'unshift',
        ],
    ],
    [
        String.prototype,
        [
            'charAt',
            'charCodeAt',
            'codePointAt',
            'concat',
            'endsWith',
            'includes',
            'indexOf',
            'lastIndexOf',
            'match',
            'matchAll',
            'padEnd',
            'padStart',
            'repeat',
            'replace',
            'replaceAll',
            'search',
            'slice',
            'split',
            'startsWith',
            'substring',
            'toLowerCase',
            'toUpperCase',
            'trim',
            'trimEnd',
            'trimStart',
        ],
    ],
    [RegExp.prototype, ['test']],
    [Map.prototype, ['clear', 'delete', 'entries', 'forEach', 'get', 'has', 'keys', 'set', 'values']],
    [Set.prototype, ['add', 'clear', 'delete', 'entries', 'forEach', 'has', 'keys', 'values']],
    [Promise.prototype, ['catch', 'finally']],
]

const HOSTED_CLOUD_DEPLOYMENTS = new Set(['EU', 'US', 'DEV'])

function createReadOnlyDescriptor(): PropertyDescriptor {
    const descriptor = Object.create(null) as PropertyDescriptor
    descriptor.writable = false
    return descriptor
}

export function shouldSealIntrinsics(env: NodeJS.ProcessEnv = process.env): boolean {
    const cloudDeployment = env.CLOUD_DEPLOYMENT?.trim().toUpperCase() ?? ''
    if (HOSTED_CLOUD_DEPLOYMENTS.has(cloudDeployment)) {
        return true
    }
    const nodeEnv = env.NODE_ENV?.toLowerCase() ?? ''
    if (nodeEnv.startsWith('test') || nodeEnv.startsWith('dev')) {
        return env.SEAL_INTRINSICS !== 'false'
    }
    return true
}

function lockPrototypeMethods(): void {
    const readOnly = createReadOnlyDescriptor()
    for (const [prototype, keys] of LOCKED_PROTOTYPE_METHODS) {
        for (const key of keys) {
            const descriptor = Object.getOwnPropertyDescriptor(prototype, key)
            if (descriptor && 'value' in descriptor && descriptor.writable) {
                Object.defineProperty(prototype, key, readOnly)
            }
        }
    }
}

function sealBuiltInPrototypes(): void {
    lockPrototypeMethods()
    for (const prototype of SEALED_PROTOTYPES) {
        Object.seal(prototype)
    }
}

if (shouldSealIntrinsics()) {
    sealBuiltInPrototypes()
}
