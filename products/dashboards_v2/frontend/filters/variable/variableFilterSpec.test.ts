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

    it('keeps a multiselect pick a list and sends a custom all value', () => {
        const multi = { ...service, config: { ...service.config, multi: true } }
        expect(appliedVariables([multi], 'select {variables.service}')).toEqual({
            service: { values: ['api'], multi: true },
        })
        const prod = { ...region, config: { ...region.config, allValue: 'prod-.*' } }
        expect(appliedVariables([prod], 'up{region=~"$region"}')).toEqual({
            region: { values: ['eu', 'us'], all: true, allValue: 'prod-.*' },
        })
    })

    it('sends the value type so SQL binds a pick as a number or a boolean', () => {
        const count = {
            ...service,
            config: { name: 'count', source: 'textbox', valueType: 'number' },
            value: { values: ['10'] },
        }
        expect(appliedVariables([count], 'select {variables.count}')).toEqual({
            count: { values: ['10'], valueType: 'number' },
        })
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
