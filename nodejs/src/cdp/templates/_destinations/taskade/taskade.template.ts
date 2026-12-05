import { HogFunctionTemplate } from '~/cdp/types'

export const template: HogFunctionTemplate = {
    free: false,
    status: 'stable',
    type: 'destination',
    id: 'template-taskade',
    name: 'Taskade',
    description: 'Create Taskade tasks from event data',
    icon_url: '/static/services/taskade.png',
    category: ['Productivity'],
    code_language: 'hog',
    code: `
// Taskade refuses the whole request when task content is longer than 2000 characters. A long
// person name or event property can push the rendered text past that, so cut it here instead.
let content := substring(inputs.content, 1, 2000)

let res := fetch('https://www.taskade.com/api/v2/createTask', {
    'method': 'POST',
    'headers': {
        'Authorization': f'Bearer {inputs.access_token}',
        'Content-Type': 'application/json'
    },
    'body': {
        'projectId': inputs.project_id,
        'tasks': [
            {
                'contentType': 'text/markdown',
                'content': content,
                'placement': 'beforeend'
            }
        ]
    }
})

if (res.status < 200 or res.status >= 300) {
    throw Error(f'Error from taskade.com (status {res.status}): {res.body}')
}
`,
    inputs_schema: [
        {
            key: 'access_token',
            type: 'string',
            label: 'Personal access token',
            description: 'Create a personal access token in Taskade under Settings > API.',
            secret: true,
            required: true,
        },
        {
            key: 'project_id',
            type: 'string',
            label: 'Project ID',
            description: 'ID of the Taskade project to add tasks to.',
            secret: false,
            required: true,
        },
        {
            key: 'content',
            type: 'string',
            label: 'Task',
            description: 'Text of the task, in Markdown. Text past 2000 characters is cut off.',
            default: '{person.name} triggered {event.event} ([view in PostHog]({event.url}))',
            secret: false,
            required: true,
        },
    ],
}
