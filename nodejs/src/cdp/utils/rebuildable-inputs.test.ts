import { createHash } from 'node:crypto'

import type { HogFunctionMappingType, HogFunctionType } from '../types'
import { HogConfigurationError } from './hog-error-classification'
import { findRebuildMapping, mappingFingerprint } from './rebuildable-inputs'

const mapping: HogFunctionMappingType = {
    name: 'Purchase',
    inputs: {},
    filters: {
        events: [{ id: 'purchase', type: 'events' }],
        bytecode: ['_H', 1, 29],
        bytecode_sig: 'v1.signature',
    },
}

// What a pod from before signatures stored: the signature was part of the hashed filters.
const preSignatureFingerprint = createHash('sha256')
    .update(
        JSON.stringify({
            filters: { bytecode_sig: 'v1.signature', events: [{ id: 'purchase', type: 'events' }] },
            name: 'Purchase',
        })
    )
    .digest('hex')
    .slice(0, 32)

describe('findRebuildMapping', () => {
    const hogFunction = { mappings: [mapping] } as unknown as HogFunctionType

    it.each([
        ['queued by a pod that ignores the signature', mappingFingerprint(mapping)],
        ['queued by a pod from before signatures', preSignatureFingerprint],
    ])('finds the mapping of a job %s', (_name, fingerprint) => {
        expect(findRebuildMapping(hogFunction, { mapping: { index: 0, fingerprint } })).toBe(mapping)
    })

    it('refuses a job whose mapping filters changed', () => {
        expect(() => findRebuildMapping(hogFunction, { mapping: { index: 0, fingerprint: 'changed' } })).toThrow(
            HogConfigurationError
        )
    })
})
