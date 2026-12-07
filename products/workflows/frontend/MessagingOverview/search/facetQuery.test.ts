import {
    FacetQuery,
    MAX_FACET_FILTERS,
    buildFacetSuggestions,
    completedFacetFilter,
    facetFiltersToParam,
    parseFacetQuery,
    serializeFacetQuery,
} from './facetQuery'
import { ACTIVITY_FACETS, MESSAGE_FACETS } from './facets'

describe('facetQuery', () => {
    it.each<[string, string, FacetQuery]>([
        [
            'known keys become filters and the rest stays text',
            'type:broadcast welcome flow',
            { filters: [{ key: 'type', value: 'broadcast', negated: false }], text: 'welcome flow' },
        ],
        [
            'aliases and labels resolve to the canonical key and value',
            'is:"Partly sent" kind:Workflow',
            {
                filters: [
                    { key: 'status', value: 'partially_sent', negated: false },
                    { key: 'type', value: 'workflow', negated: false },
                ],
                text: '',
            },
        ],
        [
            'a negated filter on a negatable facet excludes',
            '-channel:push',
            { filters: [{ key: 'channel', value: 'push', negated: true }], text: '' },
        ],
        [
            'a quoted value keeps its spaces',
            'tag:"big launch"',
            { filters: [{ key: 'tag', value: 'big launch', negated: false }], text: '' },
        ],
        ['a strict facet drops a value it does not know', 'status:exploded', { filters: [], text: '' }],
        ['an unknown key stays as text', 'colour:red', { filters: [], text: 'colour:red' }],
        ['a key still being typed is left out', 'tag:', { filters: [], text: '' }],
        [
            'a repeated filter appears once',
            'tag:alpha tag:alpha',
            { filters: [{ key: 'tag', value: 'alpha', negated: false }], text: '' },
        ],
    ])('parses messages: %s', (_, input, expected) => {
        expect(parseFacetQuery(input, MESSAGE_FACETS)).toEqual(expected)
    })

    it.each<[string, string, FacetQuery]>([
        [
            'a single-value facet keeps the last value',
            'status:failed status:bounced',
            { filters: [{ key: 'status', value: 'bounced', negated: false }], text: '' },
        ],
        ['a negated filter on a facet that cannot exclude is dropped', '-status:failed', { filters: [], text: '' }],
    ])('parses activity: %s', (_, input, expected) => {
        expect(parseFacetQuery(input, ACTIVITY_FACETS)).toEqual(expected)
    })

    it('serializes a query that parses back to the same filters', () => {
        const query = parseFacetQuery('-type:workflow tag:"big launch" owner:abc hello', MESSAGE_FACETS)

        expect(parseFacetQuery(serializeFacetQuery(query), MESSAGE_FACETS)).toEqual(query)
    })

    it('caps the filters and the server filter param at the limit', () => {
        const input = Array.from({ length: MAX_FACET_FILTERS + 5 }, (_, index) => `tag:t${index}`).join(' ')
        const { filters } = parseFacetQuery(input, MESSAGE_FACETS)

        expect([filters.length, facetFiltersToParam(filters).at(-1)]).toEqual([
            MAX_FACET_FILTERS,
            `tag:t${MAX_FACET_FILTERS + 4}`,
        ])
    })

    it('writes the server filter param with the exclusion prefix', () => {
        const { filters } = parseFacetQuery('-type:transactional status:paused', MESSAGE_FACETS)

        expect(facetFiltersToParam(filters)).toEqual(['-type:transactional', 'status:paused'])
    })

    it.each<[string, string, string[]]>([
        ['keys matching the typed prefix', 'st', ['status']],
        ['only negatable keys after a dash', '-', ['type', 'channel', 'status', 'tag', 'owner']],
        ['values matching the typed fragment', 'channel:pu', ['push']],
    ])('suggests %s', (_, input, expected) => {
        const suggestions = buildFacetSuggestions(input, MESSAGE_FACETS)

        expect(
            suggestions.map((suggestion) => (suggestion.kind === 'value' ? suggestion.value : suggestion.key))
        ).toEqual(expected)
    })

    it('never suggests a dash on the activity facets, which cannot exclude', () => {
        expect([
            buildFacetSuggestions('-', ACTIVITY_FACETS),
            buildFacetSuggestions('-status:', ACTIVITY_FACETS),
        ]).toEqual([[], []])
    })

    it('leaves an applied value out of the suggestions', () => {
        const applied = [{ key: 'channel', value: 'email', negated: false }]

        expect(
            buildFacetSuggestions('channel:', MESSAGE_FACETS, applied).map((suggestion) => suggestion.label)
        ).toEqual(['Push'])
    })

    it.each<[string, ReturnType<typeof completedFacetFilter>]>([
        ['status:paused', { key: 'status', value: 'paused', negated: false }],
        ['status:paused hello', null],
        ['hello', null],
        ['status:', null],
    ])('treats %p as a complete chip: %p', (input, expected) => {
        expect(completedFacetFilter(input, MESSAGE_FACETS)).toEqual(expected)
    })
})
