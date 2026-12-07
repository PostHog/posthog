import { makeErrorListItem } from '../errors/testFixtures'
import { makeToolListItem } from '../tools/testFixtures'
import { errorRowOf, recentTracesLoadOf, rowWithKey, shownItem, toolRowOf, valueFor } from './diagnosticsDrawerReads'

const REQUEST = { name: 'search_orders', params: { date_from: '-7d' } }
const PARAMS = { date_from: '-7d' }
const ROW = { key: 'c2VhcmNo', text: 'from the row' }
const DETAIL = { key: 'c2VhcmNo', text: 'from the detail' }

describe('diagnosticsDrawerReads', () => {
    it.each([
        ['the same request', REQUEST, 'read'],
        ['another entity', { ...REQUEST, name: 'get_weather' }, null],
        ['another selection', { ...REQUEST, params: { date_from: '-24h' } }, null],
        ['no open entity', null, null],
    ])('shows a value read for %s only when it answered that request', (_name, request, expected) => {
        expect(valueFor({ request: REQUEST, value: 'read' }, request)).toEqual(expected)
    })

    it.each([
        ['the detail over the row', DETAIL, { item: ROW, params: PARAMS }, null, DETAIL],
        ['the row while the detail loads', null, { item: ROW, params: PARAMS }, null, ROW],
        [
            'nothing from a row counted in another selection',
            null,
            { item: ROW, params: { date_from: '-24h' } },
            null,
            null,
        ],
        ['nothing for an entity not found', null, { item: ROW, params: PARAMS }, 'not_found', null],
    ] as const)('shows %s', (_name, detailItem, seed, failure, expected) => {
        expect(shownItem(detailItem, seed, { key: ROW.key, params: PARAMS }, failure)).toEqual(expected)
    })

    it('takes the text of any read of the open key, whatever its selection', () => {
        expect(rowWithKey(ROW.key, [null, { key: 'b3RoZXI', text: 'other' }, ROW])).toEqual(ROW)
        expect(rowWithKey(null, [ROW])).toBeNull()
    })

    it.each([
        ['errorRowOf', errorRowOf, makeErrorListItem(), makeToolListItem()],
        ['toolRowOf', toolRowOf, makeToolListItem(), makeErrorListItem()],
    ] as const)('%s takes a row of its own kind only', (_name, rowOf, own, other) => {
        expect([rowOf(own), rowOf(other), rowOf(null)]).toEqual([own, null, null])
    })

    it.each([
        ['an entity not found with no text', false, 'not_found', { status: 'ready', value: [] }],
        ['a failed detail with no text', false, 'failed', { status: 'error' }],
        ['a known text whatever the detail', true, 'failed', { status: 'loading' }],
    ] as const)('shows the recent traces of %s', (_name, textKnown, failure, expected) => {
        expect(recentTracesLoadOf(null, false, textKnown, failure)).toEqual(expected)
    })
})
