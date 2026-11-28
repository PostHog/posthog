import { HogFunctionTemplate } from '~/cdp/types'

export const template: HogFunctionTemplate = {
    free: true,
    status: 'hidden',
    type: 'destination',
    id: 'template-posthog-call-mcp-tool',
    name: 'Call MCP tool',
    description: 'Run one approved tool through the workflow’s shared connection.',
    icon_url: '/static/posthog-icon.svg',
    category: ['Custom'],
    code_language: 'hog',
    code: `
let response := postHogCallMcpTool(inputs.server, inputs.tool, inputs.arguments)
if (response.status != 200) {
  throw Error(response.body.detail ?? 'MCP tool call failed')
}
return response.body
`,
    inputs_schema: [
        { key: 'server', type: 'string', label: 'Connected server ID', required: true, secret: false },
        { key: 'tool', type: 'string', label: 'Tool name', required: true, secret: false },
        { key: 'arguments', type: 'json', label: 'Tool arguments', default: {}, required: false, secret: false },
    ],
}
