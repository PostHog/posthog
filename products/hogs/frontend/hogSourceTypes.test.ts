import type { HogContextSourceApi } from './generated/api.schemas'
import { sourceMatches } from './hogSourceTypes'

it('distinguishes a saved GitHub reference from a repository approved for task runs', () => {
    const reference: HogContextSourceApi = {
        id: 'ref',
        connection: 'github',
        kind: 'resource',
        key: 'example-team/field-notes',
        label: 'Field notes',
    }
    const repository: HogContextSourceApi = {
        ...reference,
        id: 'repo',
        kind: 'repository',
        key: 'Example-Team/Field-Notes',
    }
    expect(sourceMatches([reference], repository)).toEqual({ reference })
    expect(sourceMatches([reference, repository], repository)).toEqual({ linked: repository, reference })
    expect(sourceMatches([reference], { ...repository, key: 'example-team/weather' })).toEqual({})
})
