import { createHash } from 'node:crypto'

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

const fingerprintOf = (filters: Record<string, unknown>): string =>
    createHash('sha256')
        .update(JSON.stringify({ filters, name: 'Purchase' }))
        .digest('hex')
        .slice(0, 32)

// What a pod from before signatures computes, both for the jobs it queues and for the jobs it runs.
const preSignatureFingerprint = fingerprintOf({
    bytecode_sig: 'v1.signature',
    events: [{ id: 'purchase', type: 'events' }],
})
const unsignedFingerprint = fingerprintOf({ events: [{ id: 'purchase', type: 'events' }] })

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
