import { appliedVariables, variableNameProblem } from './variableFilterSpec'

describe('appliedVariables', () => {
    const service = {
        id: 'a',
        type: 'variable',
        config: { name: 'service', source: 'custom' },
        value: { values: ['api'] },
    }
    const region = {
        id: 'b',
        type: 'variable',
        config: { name: 'region', source: 'custom', options: ['eu', 'us'] },
        value: { values: [], all: true },
    }
    const browser = { id: 'c', type: 'property', config: { key: '$browser' }, value: [] }

    it('sends a query only the variables its text names, so other charts keep their cache key', () => {
        expect(appliedVariables([service, region, browser], 'up{service="$service"}')).toEqual({
            service: { values: ['api'] },
        })
        expect(appliedVariables([service, region], 'select 1')).toBeUndefined()
        expect(appliedVariables([service], 'up{job="$service_name"}')).toBeUndefined()
        expect(appliedVariables([region], 'x IN {variables.region}')).toEqual({
            region: { values: ['eu', 'us'], all: true },
        })
        expect(appliedVariables([service], 'select {variables.service}')).toEqual({ service: { values: ['api'] } })
        expect(appliedVariables([{ ...service, value: { values: [] } }], 'select {variables.service}')).toBeUndefined()
    })

    it.each([
        ['service', 'Another variable is already called service'],
        ['__interval', 'Names starting with two underscores are reserved'],
        ['my-service', 'Use letters, digits and underscores, starting with a letter'],
        ['env', undefined],
    ])('checks the name %s', (name, problem) => {
        expect(variableNameProblem(name, [{ ...service, label: 'Service' }])).toBe(problem)
    })
})
