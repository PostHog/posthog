export const SEALED_PROTOTYPES: readonly object[] = [
    Object.prototype,
    Array.prototype,
    Function.prototype,
    String.prototype,
    Number.prototype,
    Boolean.prototype,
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
    [Function.prototype, ['call', 'apply']],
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
    [Map.prototype, ['clear', 'delete', 'entries', 'forEach', 'get', 'has', 'keys', 'set', 'values']],
    [Set.prototype, ['add', 'clear', 'delete', 'entries', 'forEach', 'has', 'keys', 'values']],
    [Promise.prototype, ['catch', 'finally']],
]

export const READONLY_DATA_PROTOTYPE_METHODS: readonly (readonly [object, readonly PropertyKey[]])[] = [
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
]

const HOSTED_CLOUD_DEPLOYMENTS = new Set(['EU', 'US', 'DEV'])
const { create, defineProperty, getOwnPropertyDescriptor, seal } = Object

function isObjectOrFunction(value: unknown): value is object {
    return (typeof value === 'object' && value !== null) || typeof value === 'function'
}

function createOwnDataDescriptor(value: unknown): PropertyDescriptor {
    const descriptor = create(null) as PropertyDescriptor
    descriptor.value = value
    descriptor.writable = true
    descriptor.enumerable = true
    descriptor.configurable = true
    return descriptor
}

function createReadonlyDataDescriptor(value: unknown, enumerable: boolean): PropertyDescriptor {
    const descriptor = create(null) as PropertyDescriptor
    descriptor.value = value
    descriptor.writable = false
    descriptor.enumerable = enumerable
    descriptor.configurable = false
    return descriptor
}

function createOverrideSafeDescriptor(
    prototype: object,
    key: PropertyKey,
    original: unknown,
    enumerable: boolean
): PropertyDescriptor {
    const getter = function (): unknown {
        return original
    }
    defineProperty(getter, 'originalValue', createReadonlyDataDescriptor(original, false))
    const descriptor = create(null) as PropertyDescriptor
    descriptor.get = getter
    descriptor.set = function (this: unknown, value: unknown): void {
        if (this === prototype || !isObjectOrFunction(this)) {
            throw new TypeError(`Cannot assign to read only property '${String(key)}'`)
        }
        defineProperty(this, key, createOwnDataDescriptor(value))
    }
    descriptor.enumerable = enumerable
    descriptor.configurable = false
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
    for (const [prototype, keys] of LOCKED_PROTOTYPE_METHODS) {
        for (const key of keys) {
            const descriptor = getOwnPropertyDescriptor(prototype, key)
            if (descriptor && 'value' in descriptor && descriptor.writable) {
                defineProperty(
                    prototype,
                    key,
                    createOverrideSafeDescriptor(prototype, key, descriptor.value, Boolean(descriptor.enumerable))
                )
            }
        }
    }
    for (const [prototype, keys] of READONLY_DATA_PROTOTYPE_METHODS) {
        for (const key of keys) {
            const descriptor = getOwnPropertyDescriptor(prototype, key)
            if (descriptor && 'value' in descriptor && descriptor.writable) {
                defineProperty(
                    prototype,
                    key,
                    createReadonlyDataDescriptor(descriptor.value, Boolean(descriptor.enumerable))
                )
            }
        }
    }
}

function sealBuiltInPrototypes(): void {
    lockPrototypeMethods()
    for (const prototype of SEALED_PROTOTYPES) {
        seal(prototype)
    }
}

if (shouldSealIntrinsics()) {
    sealBuiltInPrototypes()
}
