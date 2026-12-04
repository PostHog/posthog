import { ApiError } from 'lib/api-error'

export type ContentAutopilotPromptsError = 'forbidden' | 'failed'

/** A 403 means the project can't use AI visibility, which has its own screen. Any other failure can be retried. */
export const promptsErrorFrom = (error: unknown): ContentAutopilotPromptsError =>
    error instanceof ApiError && error.status === 403 ? 'forbidden' : 'failed'
