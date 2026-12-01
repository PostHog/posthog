import type { AiFirstHandoffLogicProps } from 'scenes/max/aiFirstCreate/aiFirstHandoffLogic'
import { projectLogic } from 'scenes/projectLogic'
import { urls } from 'scenes/urls'

import { hogFlowsList } from '../generated/api'

// pinned: MCP tool name from products/workflows/mcp/tools.yaml
const CREATE_WORKFLOW_TOOL = 'workflows-create'

export async function findCreatedWorkflowId(name: unknown): Promise<string | null> {
    const search = typeof name === 'string' && name.trim() ? name.trim() : undefined
    if (!search) {
        return null
    }
    const projectId = String(projectLogic.findMounted()?.values.currentProjectId)
    const { results } = await hogFlowsList(projectId, { search, limit: 5 })
    const match = results
        .filter((workflow) => workflow.name === search)
        .sort((a, b) => b.created_at.localeCompare(a.created_at))[0]
    return match?.id ?? null
}

export const NEW_WORKFLOW_HANDOFF: AiFirstHandoffLogicProps = {
    toolName: CREATE_WORKFLOW_TOOL,
    findCreatedId: (innerInput) => findCreatedWorkflowId(innerInput?.name),
    urlFor: (id) => urls.workflow(id, 'workflow'),
    notOpenedMessage: 'Your workflow was created, but it could not be opened. Find it in the workflows list.',
    // pinned: analytics event names
    eventPrefix: 'workflow ai composer',
    createdEvent: 'workflow ai composer created workflow',
    createdIdProperty: 'workflow_id',
}
