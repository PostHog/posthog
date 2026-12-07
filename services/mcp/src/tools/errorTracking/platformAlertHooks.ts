import type { Schemas } from '@/api/generated'
import type { ToolHooks } from '@/tools/tool-hooks'
import type { Context } from '@/tools/types'

export function assertErrorTrackingPlatformAlert(result: unknown): void {
    if (
        typeof result !== 'object' ||
        result === null ||
        !('source_kind' in result) ||
        result.source_kind !== 'error_tracking'
    ) {
        throw new Error("This is not an Error tracking platform alert. Use the source product's alert tools instead.")
    }
}

async function beforeRequest<T extends { id: string }>(context: Context, params: T): Promise<T> {
    const projectId = await context.stateManager.getProjectId()
    const alert = await context.api.request<Schemas.PlatformAlertConfiguration>({
        method: 'GET',
        path: `/api/projects/${encodeURIComponent(String(projectId))}/platform_alerts/${encodeURIComponent(params.id)}/`,
    })
    assertErrorTrackingPlatformAlert(alert)
    return params
}

export default { beforeRequest } satisfies ToolHooks<{ id: string }>
