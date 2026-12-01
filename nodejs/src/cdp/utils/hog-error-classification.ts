import { HogVMErrorKind, HogVMException } from '@posthog/hogvm'

export type HogErrorClass = 'data' | 'legacy' | 'drift' | 'bug' | 'limit' | 'config' | 'platform'

export class HogConfigurationError extends Error {}

export type HogErrorContract = {
    bytecodeContract?: string
    runtimeContract: string
}

type KindedError = { kind: HogVMErrorKind }

const KINDS: ReadonlySet<string> = new Set<HogVMErrorKind>(['contract', 'data', 'limit'])

export const isHogVMErrorKind = (value: unknown): value is HogVMErrorKind =>
    typeof value === 'string' && KINDS.has(value)

const isHogVMException = (error: object): error is KindedError =>
    error instanceof HogVMException || isHogVMErrorKind((error as Partial<KindedError>).kind)

function findHogVMException(error: unknown): KindedError | undefined {
    let current: unknown = error
    for (let depth = 0; depth < 10 && typeof current === 'object' && current !== null; depth++) {
        if (isHogVMException(current)) {
            return current
        }
        current = (current as { cause?: unknown }).cause
    }
    return undefined
}

export const isHogVMError = (error: unknown): boolean => findHogVMException(error) !== undefined

export const isHogLimitError = (error: unknown): boolean => findHogVMException(error)?.kind === 'limit'

const BYTECODE_CONTRACT = 'bytecodeContract'

export function withBytecodeContract<T>(error: T, bytecodeContract: string | undefined): T {
    if (bytecodeContract !== undefined && typeof error === 'object' && error !== null) {
        Object.defineProperty(error, BYTECODE_CONTRACT, { value: bytecodeContract, enumerable: false })
    }
    return error
}

export function bytecodeContractOf(error: unknown): string | undefined {
    if (typeof error !== 'object' || error === null) {
        return undefined
    }
    const value = (error as Record<string, unknown>)[BYTECODE_CONTRACT]
    return typeof value === 'string' ? value : undefined
}

export function classifyHogError(error: unknown, contract: HogErrorContract): HogErrorClass {
    if (error instanceof HogConfigurationError) {
        return 'config'
    }
    const vmError = findHogVMException(error)
    if (!vmError) {
        return 'platform'
    }
    switch (vmError.kind) {
        case 'data':
            return 'data'
        case 'limit':
            return 'limit'
        case 'contract':
            if (!contract.bytecodeContract) {
                return 'legacy'
            }
            return contract.bytecodeContract === contract.runtimeContract ? 'bug' : 'drift'
    }
}
