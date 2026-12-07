import type { HogFunctionMappingType, HogFunctionType } from '../types'
import { HogConfigurationError } from './hog-error-classification'
import { findRebuildMapping, mappingFingerprint, rebuildableInputsSource } from './rebuildable-inputs'

const mapping: HogFunctionMappingType = {
    name: 'Purchase',
    inputs: {},
    filters: {
        events: [{ id: 'purchase', type: 'events' }],
        bytecode: ['_H', 1, 29],
        bytecode_sig: 'v1.signature',
    },
}

// What a pod from before signatures computed for this mapping, for the jobs it queued and the jobs it ran. Fixed, because
// it is the format already in queued jobs.
const preSignatureFingerprint = '09b6e03668fc43f444f08ae2a8031216'
// The same mapping before Django signed its filters.
const unsignedFingerprint = '6786c5787f4a0a5d035673f32e9a1a85'

describe('findRebuildMapping', () => {
    const hogFunction = { mappings: [mapping] } as unknown as HogFunctionType

    it.each([
        ['queued by this pod', mappingFingerprint(mapping)],
        ['queued by a pod from before signatures', preSignatureFingerprint],
        ['queued before the mapping was signed', unsignedFingerprint],
    ])('finds the mapping of a job %s', (_name, fingerprint) => {
        expect(findRebuildMapping(hogFunction, { mapping: { index: 0, fingerprint } })).toBe(mapping)
    })

    it('queues jobs that a pod from before signatures can still run', () => {
        expect(rebuildableInputsSource(hogFunction, mapping).mapping?.fingerprint).toBe(preSignatureFingerprint)
    })

    it('refuses a job whose mapping filters changed', () => {
        expect(() => findRebuildMapping(hogFunction, { mapping: { index: 0, fingerprint: 'changed' } })).toThrow(
            HogConfigurationError
        )
    })
})
