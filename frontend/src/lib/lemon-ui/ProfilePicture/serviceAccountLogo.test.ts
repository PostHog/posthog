import { serviceAccountLogo } from './serviceAccountLogo'

describe('serviceAccountLogo', () => {
    test.each([
        ['Claude agents', '/static/services/anthropic.svg'],
        ['Nightly Codex review', '/static/services/openai.svg'],
        ['GPT-5 triage', '/static/services/openai.svg'],
        ['GitHub Actions deploys', '/static/services/github.png'],
        ['Grok Build reviews', '/static/services/cursor.svg'],
        ['github_actions', '/static/services/github.png'],
        ['hugging_face_sync', '/static/services/hugging_face.png'],
        ['Azure DevOps pipelines', '/static/services/azure.png'],
        ['Azure OpenAI evals', '/static/services/openai.svg'],
        ['Hugging-Face sync', '/static/services/hugging_face.png'],
        ['trigger.dev jobs', '/static/services/trigger_dev.png'],
        ['Precursor sync', null],
        ['Argonaut exports', null],
        ['Data sync', null],
    ])('picks the logo for %s', (name, expected) => {
        expect(serviceAccountLogo(name)?.src ?? null).toBe(expected)
    })
})
