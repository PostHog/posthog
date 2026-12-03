import { manifest } from '../manifest'

describe('the /models redirect', () => {
    const redirect = manifest.redirects?.['/models'] as (
        params: Record<string, any>,
        searchParams: Record<string, any>,
        hashParams: Record<string, any>
    ) => string

    it.each([
        [{}, '/data-catalog'],
        [
            { tab: 'lineage', search: '+orders+', node_id: 'n1' },
            '/data-catalog?search=%2Borders%2B&node_id=n1&tab=lineage',
        ],
        [{ tab: 'data-quality', status: 'failing' }, '/data-catalog?status=failing&tab=data-quality'],
        [{ tab: 'models' }, '/data-catalog?tab=tables'],
        [{ tab: 'overview' }, '/data-catalog'],
        [{ tab: 'constructor' }, '/data-catalog'],
    ])('sends the Models link params %j to %s', (searchParams, expected) => {
        expect(redirect({}, searchParams, {})).toEqual(expected)
    })
})
