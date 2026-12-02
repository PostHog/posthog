import fs from 'fs'
import path from 'path'

import { SUPPORT_WORKFLOW_TEMPLATE_GROUPS } from './supportWorkflowTemplates'

const TEMPLATES_DIR = path.resolve(__dirname, '../../../../workflows/backend/templates')

function supportTemplateIds(): string[] {
    return fs
        .readdirSync(TEMPLATES_DIR)
        .filter((file) => file.endsWith('.json'))
        .map((file) => JSON.parse(fs.readFileSync(path.join(TEMPLATES_DIR, file), 'utf8')))
        .filter((template) => template.tags?.includes('support'))
        .map((template) => template.id)
}

describe('supportWorkflowTemplates', () => {
    it('lists every support-tagged workflow template exactly once', () => {
        const listedIds = SUPPORT_WORKFLOW_TEMPLATE_GROUPS.flatMap((group) =>
            group.templates.map((template) => template.templateId)
        )

        expect([...listedIds].sort()).toEqual(supportTemplateIds().sort())
    })
})
