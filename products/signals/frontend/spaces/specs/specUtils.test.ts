import { ApiError } from 'lib/api-error'

import {
    SignalReportStatusEnumApi,
    SignalSpaceSpecStateEnumApi,
    type SpaceSpecApi,
    SpaceSpecProposerKindEnumApi,
} from 'products/signals/frontend/generated/api.schemas'

import { parseSpaceApiError } from '../spaceErrors'
import {
    buildSpecAgentPrompt,
    formatReportStatusLabel,
    formatSpecEvidenceCount,
    groupSpecsByState,
    SPEC_BODY_MAX_BYTES,
    SPEC_ERROR_FIELDS,
    SPEC_TITLE_MAX_LENGTH,
    validateSpecDraft,
} from './specUtils'

const SPACE_ID = '11111111-1111-4111-8111-111111111111'

function makeSpec(id: string, state: SignalSpaceSpecStateEnumApi, overrides: Partial<SpaceSpecApi> = {}): SpaceSpecApi {
    return {
        id,
        title: `Spec ${id}`,
        state,
        owner: null,
        proposed_by: { kind: SpaceSpecProposerKindEnumApi.Person, name: 'Alex Rivera' },
        evidence: [],
        evidence_count: 0,
        notebook_short_id: `nb-${id}`,
        body_version: 1,
        created_at: '2026-12-04T10:00:00Z',
        updated_at: '2026-12-04T10:00:00Z',
        ...overrides,
    }
}

describe('specUtils', () => {
    it('groups active specs in Proposed, Draft, Ready, Building, Done order and hides Dismissed by default', () => {
        const specs: SpaceSpecApi[] = [
            makeSpec('s-done', SignalSpaceSpecStateEnumApi.Done),
            makeSpec('s-dismissed', SignalSpaceSpecStateEnumApi.Dismissed),
            makeSpec('s-ready', SignalSpaceSpecStateEnumApi.Ready),
            makeSpec('s-proposed', SignalSpaceSpecStateEnumApi.Proposed),
            makeSpec('s-building', SignalSpaceSpecStateEnumApi.Building),
            makeSpec('s-draft', SignalSpaceSpecStateEnumApi.Draft),
        ]

        const activeGroups = groupSpecsByState(specs, 'all', false)
        expect(activeGroups.map((group) => group.state)).toEqual([
            SignalSpaceSpecStateEnumApi.Proposed,
            SignalSpaceSpecStateEnumApi.Draft,
            SignalSpaceSpecStateEnumApi.Ready,
            SignalSpaceSpecStateEnumApi.Building,
            SignalSpaceSpecStateEnumApi.Done,
        ])

        const withDismissed = groupSpecsByState(specs, 'all', true)
        expect(withDismissed.map((group) => group.state)).toEqual([
            SignalSpaceSpecStateEnumApi.Proposed,
            SignalSpaceSpecStateEnumApi.Draft,
            SignalSpaceSpecStateEnumApi.Ready,
            SignalSpaceSpecStateEnumApi.Building,
            SignalSpaceSpecStateEnumApi.Done,
            SignalSpaceSpecStateEnumApi.Dismissed,
        ])
    })

    it('narrows to only proposed specs in Needs you mode', () => {
        const specs: SpaceSpecApi[] = [
            makeSpec('s-draft', SignalSpaceSpecStateEnumApi.Draft),
            makeSpec('s-proposed', SignalSpaceSpecStateEnumApi.Proposed),
            makeSpec('s-dismissed', SignalSpaceSpecStateEnumApi.Dismissed),
        ]

        const groups = groupSpecsByState(specs, 'needs_you', true)
        expect(groups).toHaveLength(1)
        expect(groups[0].state).toBe(SignalSpaceSpecStateEnumApi.Proposed)
        expect(groups[0].specs.map((spec) => spec.id)).toEqual(['s-proposed'])
    })

    it('builds a copy-for-agent prompt naming inbox-space-specs-get, space id, and spec id', () => {
        const prompt = buildSpecAgentPrompt(SPACE_ID, {
            id: '22222222-2222-4222-8222-222222222222',
            title: 'Retry failed card payments',
        })

        expect(prompt).toContain('inbox-space-specs-get')
        expect(prompt).toContain(SPACE_ID)
        expect(prompt).toContain('22222222-2222-4222-8222-222222222222')
        expect(prompt).toContain('Retry failed card payments')
    })

    it.each([
        [0, '0 reports'],
        [1, '1 report'],
        [4, '4 reports'],
    ])('formats evidence count %i as %s', (count, expected) => {
        expect(formatSpecEvidenceCount(count)).toBe(expected)
    })

    it.each([
        [SignalReportStatusEnumApi.InProgress, 'In progress'],
        [SignalReportStatusEnumApi.PendingInput, 'Pending input'],
        [SignalReportStatusEnumApi.Ready, 'Ready'],
        [SignalReportStatusEnumApi.Resolved, 'Resolved'],
    ])('formats report status %s as %s', (status, expected) => {
        expect(formatReportStatusLabel(status)).toBe(expected)
    })

    it.each([
        ['   ', 'body', 'title'],
        ['x'.repeat(SPEC_TITLE_MAX_LENGTH + 1), 'body', 'title'],
        ['Valid title', 'a'.repeat(SPEC_BODY_MAX_BYTES + 1), 'body_markdown'],
        ['Valid title', '', null],
    ])('validates spec draft (%s)', (title, body, expectedField) => {
        const result = validateSpecDraft(title, body)
        expect(result?.field ?? null).toBe(expectedField)
    })

    it('extracts field and conflict version metadata from API errors', () => {
        const titleError = new ApiError('Title is required.', 400, undefined, {
            code: 'invalid_input',
            attr: 'title',
            detail: 'Title is required.',
        })
        expect(parseSpaceApiError(titleError, 'Fallback', SPEC_ERROR_FIELDS)).toEqual({
            field: 'title',
            code: 'invalid_input',
            status: 400,
            message: 'Title is required.',
            currentVersion: null,
        })

        const conflictError = {
            status: 409,
            code: 'spec_conflict',
            detail: 'The spec body changed after version 2.',
            extra: { current_version: 3 },
        }
        expect(parseSpaceApiError(conflictError, 'Fallback', SPEC_ERROR_FIELDS)).toEqual({
            field: null,
            code: 'spec_conflict',
            status: 409,
            message: 'The spec body changed after version 2.',
            currentVersion: 3,
        })
    })
})
