export function isFloatingComposeRoute(params: object | undefined): boolean {
    return (
        params !== undefined &&
        'presentation' in params &&
        params.presentation === 'composer' &&
        'entry' in params &&
        params.entry === 'compose' &&
        !('reportId' in params && params.reportId) &&
        !('taskId' in params && params.taskId) &&
        !('runId' in params && params.runId) &&
        !('conversationId' in params && params.conversationId) &&
        !('objectId' in params && params.objectId)
    )
}
