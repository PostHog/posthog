import { ErrorCode } from '@modelcontextprotocol/sdk/types.js'

export function hasErrorCode(error: unknown, code: ErrorCode): boolean {
    return typeof error === 'object' && error !== null && 'code' in error && error.code === code
}

// A host without a `tools/call` handler for apps answers MethodNotFound, so asking again can never succeed. Any other
// failure, such as a timeout, can pass on its own.
export function hostCannotCallTools(error: unknown): boolean {
    return hasErrorCode(error, ErrorCode.MethodNotFound)
}
