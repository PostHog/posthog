import api from 'lib/api'
import type { AiFirstHandoffLogicProps } from 'scenes/max/aiFirstCreate/aiFirstHandoffLogic'
import { urls } from 'scenes/urls'

import { cutTemplateSearch } from './messageTemplatesLogic'

// pinned: MCP tool name from products/workflows/mcp/email_templates.yaml
const CREATE_TEMPLATE_TOOL = 'workflows-create-email-template'

export async function findCreatedTemplateId(name: unknown): Promise<string | null> {
    const search = typeof name === 'string' && name.trim() ? name.trim() : undefined
    if (!search) {
        return null
    }
    const { results } = await api.messaging.getTemplates({
        search: cutTemplateSearch(search),
        basic: true,
    })
    const match = results
        .filter((template) => template.name === search)
        .sort((a, b) => (b.created_at ?? '').localeCompare(a.created_at ?? ''))[0]
    return match?.id ?? null
}

export const NEW_TEMPLATE_HANDOFF: AiFirstHandoffLogicProps = {
    toolName: CREATE_TEMPLATE_TOOL,
    findCreatedId: (innerInput) => findCreatedTemplateId(innerInput?.name),
    urlFor: (id) => urls.workflowsLibraryTemplate(id),
    notOpenedMessage: 'Your email template was created, but it could not be opened. Find it in the library.',
    // pinned: analytics event names
    eventPrefix: 'email template ai composer',
    createdEvent: 'email template ai composer created template',
    createdIdProperty: 'template_id',
}
