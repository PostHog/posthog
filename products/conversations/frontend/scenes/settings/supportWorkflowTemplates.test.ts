import fs from 'fs'
import path from 'path'

import { FEATURE_FLAGS } from 'lib/constants'

import { SUPPORT_WORKFLOW_TEMPLATE_GROUPS, visibleSupportWorkflowTemplateGroups } from './supportWorkflowTemplates'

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

    it.each([true, false])('shows the spam template only with the classify step, flag %s', (flagEnabled) => {
        const titles = visibleSupportWorkflowTemplateGroups({ [FEATURE_FLAGS.WORKFLOW_CLASSIFY_ACTION]: flagEnabled })
            .flatMap((group) => group.templates)
            .map((template) => template.title)

        expect(titles.includes('New ticket → tag spam')).toBe(flagEnabled)
        expect(titles).toContain('New ticket → acknowledge')
    })
})
