import { createHash } from 'crypto'

import { MmdbSource } from '~/common/utils/geoip'
import { logger } from '~/common/utils/logger'

import { KNOWN_BOT_IP_LIST, KNOWN_BOT_UA_LIST } from './bots/bots'

export const RUST_MAX_STEPS = 1_000_000

export const UNSUPPORTED_EXT_FN_ERROR = 'unsupported_ext_fn:'
export const UNKNOWN_FUNCTION_ERROR_PREFIX = 'Unknown function '
export const UNKNOWN_GLOBAL_ERROR_PREFIX = 'Unknown Global '
export const NOT_IMPLEMENTED_ERROR_PREFIX = 'Not implemented: '

export const MARSHAL_ERROR_PREFIX = 'marshal_error:'

export function isUnsupportedByRustVm(error: string): boolean {
    return (
        error.includes(UNSUPPORTED_EXT_FN_ERROR) ||
        error.startsWith(UNKNOWN_FUNCTION_ERROR_PREFIX) ||
        error.startsWith(UNKNOWN_GLOBAL_ERROR_PREFIX) ||
        error.startsWith(NOT_IMPLEMENTED_ERROR_PREFIX)
    )
}

const programKeys = new WeakMap<unknown[], string>()

export function programKey(bytecode: unknown[]): string {
    let key = programKeys.get(bytecode)
    if (key === undefined) {
        key = createHash('sha256').update(JSON.stringify(bytecode)).digest('base64')
        programKeys.set(bytecode, key)
    }
    return key
}

export interface RustExecResult {
    result?: unknown
    error?: string
    durationUs: number
    logs?: string[]
    logsTruncated?: boolean
}

export interface HogvmNodeModule {
    init(options: { mmdbPath?: string; knownBotUaList?: string[]; knownBotIpList?: string[] }): void
    executeSync(program: unknown[], globals: unknown, options?: { maxSteps?: number }): RustExecResult
    executeBatch(
        program: unknown[],
        events: unknown[],
        options?: { parallel?: boolean; maxSteps?: number }
    ): Promise<RustExecResult[]>
    registerProgram?(program: unknown[]): number
    releaseProgram?(handle: number): void
    executeRegisteredSync?(handle: number, globals: unknown, options?: { maxSteps?: number }): RustExecResult
    executeRegisteredBatch?(
        handle: number,
        events: unknown[],
        options?: { parallel?: boolean; maxSteps?: number }
    ): Promise<RustExecResult[]>
}

let cachedModule: HogvmNodeModule | null | undefined = undefined

export function loadHogvmNodeModule(options: { mmdb: MmdbSource }): HogvmNodeModule | null {
    if (cachedModule !== undefined) {
        return cachedModule
    }
    try {
        const module_: HogvmNodeModule = require('@posthog/hogvm-node')
        module_.init({
            mmdbPath: options.mmdb.kind === 'file' ? options.mmdb.path : undefined,
            knownBotUaList: KNOWN_BOT_UA_LIST,
            knownBotIpList: KNOWN_BOT_IP_LIST,
        })
        cachedModule = module_
    } catch (error) {
        cachedModule = null
        logger.warn('🦀', 'Rust HogVM native module unavailable', { error: String(error) })
    }
    return cachedModule
}

export function resetHogvmNodeModuleCacheForTests(): void {
    cachedModule = undefined
}
