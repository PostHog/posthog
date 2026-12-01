export const RERUN_QUEUE_NAME = 'rerun'

export type RerunFunctionKind = 'hog_function' | 'hog_flow'

export type RerunWrapperFunctionKind = 'hog_function_rerun' | 'hog_flow_rerun'

export const rerunWrapperKindFor = (kind: RerunFunctionKind): RerunWrapperFunctionKind =>
    kind === 'hog_flow' ? 'hog_flow_rerun' : 'hog_function_rerun'

export const isRerunWrapperKind = (kind: string): kind is RerunWrapperFunctionKind =>
    kind === 'hog_function_rerun' || kind === 'hog_flow_rerun'

export type RerunStatusValue = 'running' | 'succeeded' | 'failed' | 'canceled'

export interface RerunFilter {
    window_start: string
    window_end: string
    status?: RerunStatusValue[]
    error_kind?: string[]
    error_message_contains?: string
    max_attempts?: number
    max_count?: number
    invocation_ids?: string[]
}

export interface RerunRequest {
    filter: RerunFilter
    replay_code_sends?: boolean
}

export const RERUN_MAX_WINDOW_DAYS = 30

export interface RerunCursor {
    scheduled_at: string
    invocation_id: string
}

export type RerunPagingMode = 'run_start' | 'last_row'

export interface RerunJobProgress {
    queued: number
    skipped: number
    cursor?: RerunCursor | null
    done: boolean
    last_error?: string
    consecutive_errors?: number
    pages_processed?: number
}

export interface RerunJobState {
    function_kind: RerunFunctionKind
    function_id: string
    paging?: RerunPagingMode
    request: RerunRequest
    progress: RerunJobProgress
}

export const RERUN_PAGE_SIZE = 200

export const RERUN_MAX_CONSECUTIVE_PAGE_ERRORS = 200

export const RERUN_PAGE_ERROR_BACKOFF_MAX_MS = 60_000
