import type { ToolHooks } from '@/tools/tool-hooks'
import type { Context } from '@/tools/types'

import { assertErrorTrackingPlatformAlert } from './platformAlertHooks'

function afterResponse(_context: Context, _params: { id: string }, result: unknown): unknown {
    assertErrorTrackingPlatformAlert(result)
    return result
}

export default { afterResponse } satisfies ToolHooks<{ id: string }>
