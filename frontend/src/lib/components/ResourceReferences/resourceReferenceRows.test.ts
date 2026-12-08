import type { ResourceReferenceApi } from 'products/event_definitions/frontend/generated/api.schemas'

import { resourceReferenceRows } from './resourceReferenceRows'

function reference(type: ResourceReferenceApi['type'], name: string): ResourceReferenceApi {
    return { type, id: name, name, url: `/${type}/${name}`, created_at: null, created_by: null }
}

const REFERENCES = [
    reference('insight', 'Signups per day'),
    reference('shared_metric', 'Conversion'),
    reference('hog_function', 'Slack alert'),
    reference('workflow', 'Welcome email'),
]

describe('resourceReferenceRows', () => {
    test.each([
        ['no search lists every type but destinations', '', ['Signups per day', 'Conversion', 'Welcome email']],
        ['a search matches the name', 'welcome', ['Welcome email']],
        ['a search matches the type label', 'shared metric', ['Conversion']],
        ['a destination stays out even when the search matches it', 'slack', []],
        ['surrounding spaces are ignored', '  signups ', ['Signups per day']],
    ])('%s', (_name, search, expected) => {
        expect(resourceReferenceRows(REFERENCES, search).map((ref) => ref.name)).toEqual(expected)
    })
})
