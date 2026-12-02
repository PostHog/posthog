import { sourceMatches, type Watch } from './hogSourceTypes'

it('distinguishes a saved GitHub reference from a repository approved for task runs', () => {
    const reference: Watch = {
        id: 'ref',
        connection: 'github',
        kind: 'resource',
        key: 'example-team/field-notes',
        label: 'Field notes',
    }
    const repository: Watch = { ...reference, id: 'repo', kind: 'repository', key: 'Example-Team/Field-Notes' }
    expect(sourceMatches([reference], repository)).toEqual({ reference })
    expect(sourceMatches([reference, repository], repository)).toEqual({ linked: repository, reference })
    expect(sourceMatches([reference], { ...repository, key: 'example-team/weather' })).toEqual({})
})
