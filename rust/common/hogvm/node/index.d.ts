export interface InitOptions {
    /** Path to a GeoLite2/GeoIP2 City mmdb file, enables the geoipLookup host function. */
    mmdbPath?: string
    /** Lowercased substrings matched against user agents by isKnownBotUserAgent. */
    knownBotUaList?: string[]
    /** Exact IPs matched by isKnownBotIp. */
    knownBotIpList?: string[]
}

export interface HogExecResult {
    /** The program's return value; null/undefined when the execution errored. */
    result?: unknown
    error?: string
    durationUs: number
    /** Messages from print() calls, in call order, capped at 24 entries. */
    logs?: string[]
    /** True when print() was called past the cap and messages were dropped. */
    logsTruncated?: boolean
}

export interface ExecuteSyncOptions {
    /** Step budget for the execution (the Rust VM has no wall-clock timeout). */
    maxSteps?: number
}

export interface ExecuteBatchOptions {
    /** Fan the batch out over a rayon thread pool instead of running sequentially. */
    parallel?: boolean
    /** Step budget per execution (the Rust VM has no wall-clock timeout). */
    maxSteps?: number
}

/**
 * Load process-wide state for the transformation host functions. Idempotent; only the first call
 * takes effect.
 */
export function init(options: InitOptions): void

/**
 * Run one Hog program against one event-globals synchronously on the calling thread. This is the
 * primary-execution path for ingestion transformations: it matches the Node VM's synchronous
 * exec, with no threadpool round-trip.
 */
export function executeSync(program: unknown[], globals: unknown, options?: ExecuteSyncOptions): HogExecResult

/**
 * Run one Hog program (bytecode tokens) against many event-globals, off the JS event loop,
 * crossing the FFI boundary once for the whole batch. Returns one result per event, in input
 * order. An event whose globals can't be converted to JSON (e.g. NaN/Infinity numbers) gets a
 * `marshal_error:`-prefixed error result instead of rejecting the whole call.
 */
export function executeBatch(
    program: unknown[],
    events: unknown[],
    options?: ExecuteBatchOptions
): Promise<HogExecResult[]>

/**
 * Validate and token-decode a program once, returning a handle for `executeRegisteredSync`, so a
 * program executed repeatedly isn't re-marshalled and re-decoded per call. Invalid bytecode still
 * gets a handle — executions through it report the validation error.
 */
export function registerProgram(program: unknown[]): number

/**
 * Drop a registered program and free its slot for reuse. Releasing an unknown or already-released
 * handle is a no-op. A handle must not be executed after it is released.
 */
export function releaseProgram(handle: number): void

/** `executeSync` against a program registered with `registerProgram`. */
export function executeRegisteredSync(
    handle: number,
    globals: unknown,
    options?: ExecuteSyncOptions
): HogExecResult

/**
 * `executeBatch` against a program registered with `registerProgram`: one napi crossing for many
 * events, off the JS event loop, with no per-batch bytecode marshal or decode. Same per-event
 * `marshal_error:` salvage as `executeBatch`.
 */
export function executeRegisteredBatch(
    handle: number,
    events: unknown[],
    options?: ExecuteBatchOptions
): Promise<HogExecResult[]>

export interface FilterResult {
    matched: boolean
    /** The type of the returned value and its length when it has one, such as `String(5)`. Never the value. */
    resultType?: string | null
    error?: string | null
    durationUs: number
}

export interface ExecuteFiltersOptions {
    /** Wall-clock budget for each program. Defaults to the TypeScript VM's 5 seconds. */
    timeoutMs?: number
    /** Wall-clock budget for the whole call, finite and not negative. The program it stops errors with `Event budget of N ms exceeded`, and the programs after it with `... spent`. */
    budgetMs?: number
}

/**
 * Evaluate filter programs registered with `registerProgram` against one event's globals, which
 * cross the napi boundary once. Returns one result per handle, in order. Each program runs under the
 * TypeScript VM's timeout and memory limit, with the STL only. Throws when the globals cannot be
 * converted, such as a NaN number.
 */
export function executeFilters(handles: number[], globals: unknown, options?: ExecuteFiltersOptions): FilterResult[]

export interface FilterTraceStep {
    chunk: string
    /** The instruction's position in its chunk, counted like the TypeScript VM's telemetry. */
    ip: number
    op: string
    /** The argument types of a native call, such as `String(5)` or `Null`. Never the values. */
    operands: string[]
    produced?: string | null
}

export interface TraceFilterOptions {
    /** Wall-clock budget for the traced run. Defaults to the TypeScript VM's 5 seconds. */
    timeoutMs?: number
}

export interface FilterTrace {
    /** Only after `error` is the last step the one that failed. */
    stop: 'finished' | 'error' | 'timeout' | 'trace_limit'
    steps: FilterTraceStep[]
}

/**
 * Run one registered filter with a per-instruction trace of value types, never values, capped at
 * 10,000 instructions. Far slower than `executeFilters`, so only for a filter whose result differs.
 */
export function traceFilter(handle: number, globals: unknown, options?: TraceFilterOptions): FilterTrace
