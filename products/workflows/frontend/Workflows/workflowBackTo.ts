import { urls } from 'scenes/urls'

import { Breadcrumb } from '~/types'

import { HogFlow } from './hogflows/types'

export function workflowBackTo(workflow: HogFlow | null | undefined, id: string | undefined): Breadcrumb | undefined {
    return workflow?.origin_product === 'broadcasts' && id && id !== 'new'
        ? { key: 'broadcast', name: workflow.name || 'the broadcast', path: urls.broadcast(id) }
        : undefined
}
