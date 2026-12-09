import { sourceSchemasInstanceFilter } from './DataWarehouseMetrics'

describe('sourceSchemasInstanceFilter', () => {
    it('scopes a source to its schema ids so destination rows are not summed', () => {
        const filter = sourceSchemasInstanceFilter(['schema-a', 'schema-b'])

        expect(filter.instanceIds).toEqual(['schema-a', 'schema-b'])
        expect(filter.instanceId).toBeUndefined()
    })

    it('matches only schemaless runs when the source has no schemas', () => {
        const filter = sourceSchemasInstanceFilter([])

        expect(filter.instanceId).toEqual('')
        expect(filter.instanceIds).toBeUndefined()
    })
})
